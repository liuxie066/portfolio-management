from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts import install_linux

_REAL_SYSTEMD_CAPABILITY_PROBE = install_linux.verify_systemd_credential_capability
_REAL_SYSTEMD_CALENDAR_PROBE = install_linux.verify_systemd_calendar_expressions


@pytest.fixture(autouse=True)
def _assume_supported_systemd_credentials(monkeypatch):
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {
            "required": True,
            "verified": True,
            "checks": [
                "systemd-creds",
                "systemd-analyze verify",
                "LoadCredentialEncrypted",
            ],
        },
    )
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda calendar_specs, **kwargs: {
            "verified": True,
            "skipped": False,
            "checked_fields": sorted(calendar_specs),
        },
    )


def _args(tmp_path: Path, *extra: str):
    credential_store = tmp_path / "credstore.encrypted"
    credential_store.mkdir(parents=True, exist_ok=True)
    for name in install_linux.FEISHU_CREDENTIAL_NAMES:
        (credential_store / name).write_bytes(b"encrypted-fixture")
    install_linux.ENCRYPTED_CREDENTIAL_STORE_DIR = credential_store
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        *extra,
    ])
    if "--apply" in extra:
        paths = install_linux.build_paths(args)
        paths.config_file.parent.mkdir(parents=True, exist_ok=True)
        paths.config_file.write_text(
            "feishu:\n"
            "  agent:\n"
            "    app_id: cli_agent\n"
            "    open_id: ou_operator\n"
            "  listener:\n"
            "    app_id: cli_listener\n",
            encoding="utf-8",
        )
    return args


def test_install_linux_plan_uses_yaml_config_and_durable_receipt_timer(tmp_path):
    payload = install_linux.build_plan(_args(tmp_path))

    assert payload["success"] is True
    assert payload["dry_run"] is True
    assert payload["paths"]["config_file"].endswith("/etc/config.yaml")
    assert payload["paths"]["env_file"].endswith("/etc/portfolio-management.env")
    assert payload["paths"]["launcher"].endswith("/bin/pm")
    assert payload["systemd"]["morning"] == {
        "timer": install_linux.TIMER_NAME,
        "service": install_linux.SERVICE_NAME,
        "on_calendar": "Mon..Sat *-*-* 08:10:00 Asia/Shanghai",
        "mode": "morning",
    }
    assert payload["systemd"]["evening"] == {
        "timer": install_linux.EVENING_TIMER_NAME,
        "service": install_linux.EVENING_SERVICE_NAME,
        "on_calendar": "Mon..Fri *-*-* 17:10:00 Asia/Shanghai",
        "mode": "evening",
    }
    assert payload["systemd"]["cash_flow"] == {
        "timer": install_linux.CASH_FLOW_TIMER_NAME,
        "service": install_linux.CASH_FLOW_SERVICE_NAME,
        "on_calendar": "*-*-* *:00/15:00 Asia/Shanghai",
        "mode": "scan",
    }
    assert payload["systemd"]["enable_api_service"] is False
    assert payload["systemd"]["api"] == {
        "service": install_linux.API_SERVICE_NAME,
        "host": "127.0.0.1",
        "port": 8765,
    }
    assert payload["systemd"]["enable_quality_timer"] is False
    assert payload["systemd"]["quality"] == {
        "timer": install_linux.QUALITY_TIMER_NAME,
        "service": install_linux.QUALITY_SERVICE_NAME,
        "interval": "15min",
    }
    assert payload["systemd"]["receipts"] == {
        "timer": install_linux.RECEIPT_TIMER_NAME,
        "service": install_linux.RECEIPT_SERVICE_NAME,
        "interval": "5min",
    }
    assert payload["systemd"]["holdings_events"] == {
        "service": install_linux.HOLDINGS_EVENT_SERVICE_NAME,
        "enabled": False,
    }
    assert payload["systemd"]["enable_holdings_event_service"] is False
    assert payload["systemd"]["feishu_credentials"] == {
        "credential_names": list(install_linux.FEISHU_CREDENTIAL_NAMES),
        "capability": {
            "required": True,
            "verified": False,
            "checks": [
                "systemd-creds",
                "systemd-analyze verify",
                "LoadCredentialEncrypted",
            ],
        },
        "preflight_service": install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        "preflight_enabled": False,
        "preflight_required_before_activation": True,
    }
    assert payload["systemd"]["feishu_role_mapping"] == {
        "required_before_apply": True,
        "verified": False,
        "required_keys": [
            "feishu.agent.app_id",
            "feishu.agent.open_id",
            "feishu.listener.app_id",
        ],
    }
    assert payload["legacy_feishu_role_sources"]["copied"] is False
    assert payload["legacy_feishu_role_sources"]["values_read"] is False
    assert "daily_job_args" not in payload


def test_install_linux_rendered_config_points_runtime_dirs(tmp_path):
    args = _args(tmp_path)
    paths = install_linux.build_paths(args)
    rendered = install_linux.render_config_yaml(paths)
    payload = yaml.safe_load(rendered)

    assert payload["data"]["dir"] == str(tmp_path / "state")
    assert payload["report"]["reports_dir"] == str(tmp_path / "reports")
    assert payload["feishu"]["agent"] == {
        "app_id": "",
        "open_id": "",
    }
    assert payload["feishu"]["listener"] == {"app_id": ""}
    assert "app_secret" not in rendered
    assert payload["quality"] == {
        "read_token": "",
        "instance_id": "portfolio-management-prod",
        "accounts": ["lx", "sy"],
        "onboarded": False,
    }


def test_install_linux_apply_writes_files_without_overwriting_existing_config(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    existing = (
        "account: existing\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "  listener:\n"
        "    app_id: cli_listener\n"
    )
    paths.config_file.write_text(existing, encoding="utf-8")

    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    payload = install_linux.apply_install(args)

    assert payload["dry_run"] is False
    assert payload["writes"][str(paths.config_file)] == "verified_existing"
    assert paths.config_file.read_text(encoding="utf-8") == existing
    assert paths.env_file.exists()
    assert (tmp_path / "bin" / "pm").exists()
    assert "PORTFOLIO_CONFIG_FILE" in (tmp_path / "bin" / "pm").read_text(encoding="utf-8")
    for unit_name in (
        install_linux.SERVICE_NAME,
        install_linux.TIMER_NAME,
        install_linux.EVENING_SERVICE_NAME,
        install_linux.EVENING_TIMER_NAME,
        install_linux.CASH_FLOW_SERVICE_NAME,
        install_linux.CASH_FLOW_TIMER_NAME,
        install_linux.API_SERVICE_NAME,
        install_linux.QUALITY_SERVICE_NAME,
        install_linux.QUALITY_TIMER_NAME,
        install_linux.RECEIPT_SERVICE_NAME,
        install_linux.RECEIPT_TIMER_NAME,
        install_linux.HOLDINGS_EVENT_SERVICE_NAME,
        install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
    ):
        assert (paths.systemd_dir / unit_name).exists()
    assert commands == [["systemctl", "daemon-reload"]]


def test_install_linux_enable_starts_all_timers(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    install_linux.apply_install(_args(tmp_path, "--apply", "--enable-timer"))

    assert commands == [
        ["systemctl", "daemon-reload"],
        [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ],
        [
            "systemctl",
            "enable",
            "--now",
            install_linux.TIMER_NAME,
            install_linux.EVENING_TIMER_NAME,
            install_linux.CASH_FLOW_TIMER_NAME,
            install_linux.RECEIPT_TIMER_NAME,
        ],
    ]


def test_install_linux_enable_api_service_is_independent_from_timers(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    install_linux.apply_install(_args(tmp_path, "--apply", "--enable-api-service"))

    assert commands == [
        ["systemctl", "daemon-reload"],
        [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ],
        ["systemctl", "enable", "--now", install_linux.API_SERVICE_NAME],
    ]


def test_install_linux_enable_quality_timer_is_independent(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    install_linux.apply_install(_args(tmp_path, "--apply", "--enable-quality-timer"))

    assert commands == [
        ["systemctl", "daemon-reload"],
        [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ],
        ["systemctl", "enable", "--now", install_linux.QUALITY_TIMER_NAME],
    ]


def test_install_linux_failed_preflight_blocks_every_activation(
    tmp_path,
    monkeypatch,
):
    commands = []

    def run(command, check):
        commands.append(command)
        if command == [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ]:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(install_linux.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        install_linux.apply_install(
            _args(
                tmp_path,
                "--apply",
                "--enable-timer",
                "--enable-api-service",
                "--enable-quality-timer",
                "--enable-holdings-event-listener",
            )
        )

    assert commands == [
        ["systemctl", "daemon-reload"],
        [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ],
    ]


def test_install_linux_holdings_event_listener_is_generated_disabled_and_explicit(tmp_path, monkeypatch):
    paths = install_linux.build_paths(_args(tmp_path))
    unit = install_linux.render_holdings_event_service_unit(paths, run_user="portfolio")

    assert "events listen --confirm --json" in unit
    assert "holdings and cash-flow event listener" in unit
    assert "holdings events listen" not in unit
    assert "Restart=always" in unit
    assert "[Install]" in unit

    commands = []
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, check: commands.append(command),
    )
    payload = install_linux.apply_install(
        _args(tmp_path, "--apply", "--enable-holdings-event-listener")
    )

    assert payload["systemd"]["holdings_events"]["enabled"] is True
    assert commands == [
        ["systemctl", "daemon-reload"],
        [
            "systemctl",
            "start",
            install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        ],
        [
            "systemctl",
            "enable",
            "--now",
            install_linux.HOLDINGS_EVENT_SERVICE_NAME,
        ],
    ]


def test_combined_event_listener_docs_preserve_fx_and_holding_effect_boundaries():
    docs = install_linux.REPO_ROOT / "docs"
    listener = (docs / "holdings-event-listener-runbook.md").read_text()
    cash_flow = (docs / "cash-flow-effects-runbook.md").read_text()
    schema = (docs / "schema.md").read_text()
    deploy = (docs / "deploy-linux.md").read_text()

    assert "pm events status --json" in listener
    assert "pm events subscribe --confirm --json" in listener
    assert "Base document is the\n  subscription boundary" in listener
    assert "never confirms or applies the separate\n  CASH holding effect" in listener
    assert "no rate is guessed" in cash_flow
    assert "manual exact-record reconcile command" in cash_flow
    assert "existing local\n  FX confirmation still matches exactly" in schema
    assert "pm events listen --confirm --json" in deploy


def test_dual_feishu_app_docs_preserve_secret_and_authorization_boundaries():
    root = install_linux.REPO_ROOT
    readme = (root / "README.md").read_text(encoding="utf-8")
    example = (root / "config.example.yaml").read_text(encoding="utf-8")
    deploy = (root / "docs" / "deploy-linux.md").read_text(encoding="utf-8")
    listener = (
        root / "docs" / "holdings-event-listener-runbook.md"
    ).read_text(encoding="utf-8")

    assert "feishu.agent.app_id" in deploy
    assert "feishu.agent.open_id" in deploy
    assert "feishu.listener.app_id" in deploy
    assert "pm-feishu-agent-app-secret" in readme
    assert "pm-feishu-listener-app-secret" in readme
    assert "app_secret:" not in example
    assert "App Secret 都不写入 YAML" in readme
    assert "不配置第三个 event-only 应用" in deploy
    assert "不读取、推断、复制或提升" in deploy
    assert "portfolio-feishu-preflight.service" in deploy
    assert "不请求飞书、不订阅、不连接 listener、不发送消息" in deploy
    assert "互相独立的授权边界" in deploy
    assert "单独授权后清理明文 shadow" in deploy
    assert "精确授予以应用身份发送消息 `im:message:send_as_bot`" in deploy
    assert "等价消息发送权限" not in deploy

    prepare_marker = "仅准备 credential-capable checkout/venv"
    mapping_marker = "人工核对并写入 canonical Agent/Listener 非秘密映射"
    provision_marker = "轮换已暴露的 Agent Secret"
    apply_marker = "apply credential-capable env/units"
    preflight_marker = "secure preflight 通过"
    assert deploy.index(prepare_marker) < deploy.index(mapping_marker)
    assert deploy.index(mapping_marker) < deploy.index(provision_marker)
    assert deploy.index(provision_marker) < deploy.index(apply_marker)
    assert deploy.index(apply_marker) < deploy.index(preflight_marker)

    subscription = listener.split("## Separately confirmed subscription", 1)[1]
    subscription = subscription.split("## Separately confirmed service activation", 1)[0]
    assert "systemd-run --wait --pipe --collect" in subscription
    assert "LoadCredentialEncrypted=pm-feishu-listener-app-secret" in subscription
    assert "pm-feishu-agent-app-secret" not in subscription
    assert (
        "CREDENTIALS_DIRECTORY=/run/credentials/"
        "portfolio-feishu-subscribe-once.service"
    ) in subscription
    assert "file_type=bitable" in subscription
    assert "outbound `event_type` is\nomitted" in subscription


def test_install_linux_api_service_is_loopback_only_and_long_running(tmp_path):
    paths = install_linux.build_paths(_args(tmp_path))
    unit = install_linux.render_api_service_unit(paths, run_user="portfolio")

    assert "Type=simple" in unit
    assert (
        "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{install_linux.API_SERVICE_NAME} "
        f"{paths.python_bin} {paths.app_dir / 'scripts' / 'serve.py'} "
        "--host 127.0.0.1 --port 8765"
    ) in unit
    assert "Restart=on-failure" in unit
    assert "RestartSec=5" in unit
    assert "WantedBy=multi-user.target" in unit
    assert "--allow-remote" not in unit
    assert "scripts/service.py" not in unit
    assert "flock" not in unit


def test_install_linux_quality_units_are_read_only_scoped_and_every_15_minutes(tmp_path):
    paths = install_linux.build_paths(_args(tmp_path))
    service = install_linux.render_quality_service_unit(paths, run_user="portfolio")
    timer = install_linux.render_interval_timer_unit(
        interval="15min",
        service_name=install_linux.QUALITY_SERVICE_NAME,
        description="quality",
    )

    assert "Type=oneshot" in service
    assert (
        "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{install_linux.QUALITY_SERVICE_NAME} "
        f"/usr/bin/flock -n {install_linux.QUALITY_LOCK_FILE} "
        f"{paths.launcher_path} quality refresh --json"
    ) in service
    assert "RuntimeMaxSec=300" in service
    assert "OnBootSec=5min" in timer
    assert "OnUnitActiveSec=15min" in timer
    assert f"Unit={install_linux.QUALITY_SERVICE_NAME}" in timer
    assert "WantedBy=timers.target" in timer


def test_install_linux_receipt_units_retry_durable_outbox_every_five_minutes(tmp_path):
    paths = install_linux.build_paths(_args(tmp_path))
    service = install_linux.render_receipt_service_unit(
        paths,
        run_user="portfolio",
    )
    timer = install_linux.render_interval_timer_unit(
        interval="5min",
        service_name=install_linux.RECEIPT_SERVICE_NAME,
        description="receipts",
    )

    assert (
        "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{install_linux.RECEIPT_SERVICE_NAME} "
        f"/usr/bin/flock -n {install_linux.RECEIPT_LOCK_FILE} "
        f"{paths.launcher_path} receipts dispatch --limit 100 --confirm --json"
    ) in service
    assert "RuntimeMaxSec=60" in service
    assert "OnUnitActiveSec=5min" in timer
    assert f"Unit={install_linux.RECEIPT_SERVICE_NAME}" in timer


def test_install_linux_service_units_have_exact_feishu_credential_grants(tmp_path):
    paths = install_linux.build_paths(_args(tmp_path))
    rendered = {
        "morning": install_linux.render_service_unit(
            paths,
            run_user="portfolio",
            mode="morning",
        ),
        "evening": install_linux.render_service_unit(
            paths,
            run_user="portfolio",
            mode="evening",
        ),
        "cash_flow": install_linux.render_cash_flow_service_unit(
            paths,
            run_user="portfolio",
        ),
        "api": install_linux.render_api_service_unit(
            paths,
            run_user="portfolio",
        ),
        "quality": install_linux.render_quality_service_unit(
            paths,
            run_user="portfolio",
        ),
        "receipts": install_linux.render_receipt_service_unit(
            paths,
            run_user="portfolio",
        ),
        "events": install_linux.render_holdings_event_service_unit(
            paths,
            run_user="portfolio",
        ),
    }
    expected = {
        "morning": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "evening": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "cash_flow": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "api": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "quality": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "receipts": {install_linux.AGENT_APP_SECRET_CREDENTIAL},
        "events": set(install_linux.FEISHU_CREDENTIAL_NAMES),
    }
    expected_units = {
        "morning": install_linux.SERVICE_NAME,
        "evening": install_linux.EVENING_SERVICE_NAME,
        "cash_flow": install_linux.CASH_FLOW_SERVICE_NAME,
        "api": install_linux.API_SERVICE_NAME,
        "quality": install_linux.QUALITY_SERVICE_NAME,
        "receipts": install_linux.RECEIPT_SERVICE_NAME,
        "events": install_linux.HOLDINGS_EVENT_SERVICE_NAME,
    }

    for unit_name, unit in rendered.items():
        grants = {
            line.split("=", 1)[1]
            for line in unit.splitlines()
            if line.startswith("LoadCredentialEncrypted=")
        }
        assert grants == expected[unit_name]
        assert unit.count("Environment=PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1") == 1
        assert unit.count(
            "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
            f"CREDENTIALS_DIRECTORY=/run/credentials/{expected_units[unit_name]} "
        ) == 1
        assert "App Secret" not in unit
        assert "OM_FEISHU_BOT_APP_SECRET" not in unit


def test_install_linux_preflight_is_disabled_local_and_nonmutating(tmp_path):
    paths = install_linux.build_paths(_args(tmp_path))
    unit = install_linux.render_feishu_preflight_service_unit(
        paths,
        run_user="portfolio",
    )

    assert "Type=oneshot" in unit
    assert "[Install]" not in unit
    assert set(install_linux.FEISHU_CREDENTIAL_NAMES) == {
        line.split("=", 1)[1]
        for line in unit.splitlines()
        if line.startswith("LoadCredentialEncrypted=")
    }
    assert (
        "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{install_linux.FEISHU_PREFLIGHT_SERVICE_NAME} "
        f"{paths.launcher_path} config doctor "
        "--require-secure-feishu --json"
    ) in unit
    assert (
        "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
        f"CREDENTIALS_DIRECTORY=/run/credentials/{install_linux.FEISHU_PREFLIGHT_SERVICE_NAME} "
        f"{paths.launcher_path} events status --json"
    ) in unit
    assert "events subscribe" not in unit
    assert "events listen" not in unit
    assert "--confirm" not in unit


def test_secure_feishu_exec_overrides_conflicting_shared_env_for_every_unit(
    tmp_path,
):
    paths = install_linux.build_paths(_args(tmp_path))
    hostile_env = (
        "PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=0\n"
        "CREDENTIALS_DIRECTORY=/tmp/not-systemd-credentials\n"
    )
    assert install_linux.render_env_file(
        paths,
        existing_content=hostile_env,
    ) == hostile_env

    units = {
        install_linux.SERVICE_NAME: install_linux.render_service_unit(
            paths, run_user="portfolio", mode="morning"
        ),
        install_linux.EVENING_SERVICE_NAME: install_linux.render_service_unit(
            paths, run_user="portfolio", mode="evening"
        ),
        install_linux.CASH_FLOW_SERVICE_NAME: (
            install_linux.render_cash_flow_service_unit(
                paths, run_user="portfolio"
            )
        ),
        install_linux.API_SERVICE_NAME: install_linux.render_api_service_unit(
            paths, run_user="portfolio"
        ),
        install_linux.QUALITY_SERVICE_NAME: (
            install_linux.render_quality_service_unit(
                paths, run_user="portfolio"
            )
        ),
        install_linux.RECEIPT_SERVICE_NAME: (
            install_linux.render_receipt_service_unit(
                paths, run_user="portfolio"
            )
        ),
        install_linux.HOLDINGS_EVENT_SERVICE_NAME: (
            install_linux.render_holdings_event_service_unit(
                paths, run_user="portfolio"
            )
        ),
        install_linux.FEISHU_PREFLIGHT_SERVICE_NAME: (
            install_linux.render_feishu_preflight_service_unit(
                paths, run_user="portfolio"
            )
        ),
    }

    for unit_name, unit in units.items():
        exec_lines = [
            line for line in unit.splitlines() if line.startswith("ExecStart=")
        ]
        assert exec_lines
        expected_prefix = (
            "ExecStart=/usr/bin/env PM_REQUIRE_SECURE_FEISHU_CREDENTIALS=1 "
            f"CREDENTIALS_DIRECTORY=/run/credentials/{unit_name} "
        )
        assert all(line.startswith(expected_prefix) for line in exec_lines)


def test_systemd_credential_capability_probe_uses_exact_unit_syntax(tmp_path):
    calls = []

    def runner(command, **kwargs):
        calls.append((command, kwargs))
        unit_path = Path(command[-1])
        unit = unit_path.read_text(encoding="utf-8")
        assert unit.count("LoadCredentialEncrypted=") == 2
        assert install_linux.AGENT_APP_SECRET_CREDENTIAL in unit
        assert install_linux.LISTENER_APP_SECRET_CREDENTIAL in unit
        assert "ExecStart=/bin/true" in unit
        return subprocess.CompletedProcess(command, 0, "", "")

    result = _REAL_SYSTEMD_CAPABILITY_PROBE(
        which=lambda command: f"/usr/bin/{command}",
        runner=runner,
    )

    assert result["verified"] is True
    assert calls[0][0][0:2] == [
        "/usr/bin/systemd-analyze",
        "verify",
    ]
    assert calls[0][1] == {
        "check": False,
        "capture_output": True,
        "text": True,
    }


def test_install_linux_missing_encrypted_credential_blocks_before_target_writes(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    (
        install_linux.ENCRYPTED_CREDENTIAL_STORE_DIR
        / install_linux.LISTENER_APP_SECRET_CREDENTIAL
    ).unlink()
    monkeypatch.setattr(
        install_linux,
        "_mkdirs",
        lambda paths: (_ for _ in ()).throw(
            AssertionError("target directories must not be created")
        ),
    )

    with pytest.raises(RuntimeError, match="missing or invalid encrypted") as exc:
        install_linux.apply_install(args)

    assert install_linux.LISTENER_APP_SECRET_CREDENTIAL in str(exc.value)
    assert paths.config_file.exists()


def test_install_linux_requires_explicit_role_mapping_before_target_writes(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.config_file.unlink()
    sequence = []
    monkeypatch.setattr(
        install_linux,
        "verify_encrypted_credential_presence",
        lambda: sequence.append("credential-check"),
    )
    monkeypatch.setattr(
        install_linux,
        "_mkdirs",
        lambda paths: sequence.append("target-write"),
    )

    with pytest.raises(RuntimeError, match="role mapping not verified"):
        install_linux.apply_install(args)

    assert sequence == []
    assert not paths.config_file.exists()


def test_install_linux_does_not_promote_ambiguous_legacy_role_mapping(
    tmp_path,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.config_file.write_text(
        "feishu:\n"
        "  bitable:\n"
        "    app_id: cli_old_listener\n"
        "  conversation:\n"
        "    app_id: cli_old_agent\n"
        "    open_id: ou_operator\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="missing canonical key") as exc:
        install_linux.apply_install(args)

    assert "feishu.agent.app_id" in str(exc.value)
    assert "feishu.listener.app_id" in str(exc.value)


def test_install_linux_accepts_canonical_nonsecret_env_without_rewriting_it(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.config_file.write_text(
        "feishu:\n"
        "  agent:\n"
        "    app_id: ''\n"
        "    open_id: ''\n"
        "  listener:\n"
        "    app_id: ''\n",
        encoding="utf-8",
    )
    original = (
        "FEISHU_AGENT_APP_ID=cli_agent_env\n"
        "FEISHU_AGENT_OPEN_ID=ou_operator_env\n"
        "FEISHU_LISTENER_APP_ID=cli_listener_env\n"
    )
    paths.env_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    payload = install_linux.apply_install(args)

    assert payload["writes"][str(paths.env_file)] == "skipped_exists"
    assert paths.env_file.read_text(encoding="utf-8") == original
    assert payload["systemd"]["feishu_role_mapping"]["sources"] == {
        "feishu.agent.app_id": "target_env",
        "feishu.agent.open_id": "target_env",
        "feishu.listener.app_id": "target_env",
    }


def test_install_linux_rejects_conflicting_canonical_nonsecret_env(
    tmp_path,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.env_file.write_text(
        "FEISHU_AGENT_APP_ID=cli_different_agent\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="conflicting canonical key") as exc:
        install_linux.apply_install(args)

    assert "feishu.agent.app_id" in str(exc.value)


@pytest.mark.parametrize(
    "config_content",
    [
        (
            "feishu:\n"
            "  agent:\n"
            "    app_id: cli_agent\n"
            "    app_secret: must-never-appear\n"
            "    open_id: ou_operator\n"
            "  listener:\n"
            "    app_id: cli_listener\n"
        ),
        (
            "feishu: {agent: {app_id: cli_agent, "
            "app_secret: must-never-appear, open_id: ou_operator}, "
            "listener: {app_id: cli_listener}}\n"
        ),
    ],
)
def test_install_linux_role_mapping_rejects_plaintext_secret_without_echo(
    tmp_path,
    config_content,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.config_file.write_text(config_content, encoding="utf-8")

    with pytest.raises(RuntimeError) as exc:
        install_linux.apply_install(args)

    assert "plaintext app_secret" in str(exc.value)
    assert "must-never-appear" not in str(exc.value)


def test_install_linux_never_overwrites_prepared_config(tmp_path):
    args = _args(tmp_path, "--apply", "--overwrite-config")

    with pytest.raises(RuntimeError, match="--overwrite-config is disabled"):
        install_linux.apply_install(args)


def test_install_linux_unsupported_systemd_blocks_before_target_writes(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    sequence = []

    def unsupported():
        sequence.append("capability")
        raise RuntimeError("systemd credential capability unavailable")

    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        unsupported,
    )
    monkeypatch.setattr(
        install_linux,
        "_mkdirs",
        lambda paths: sequence.append("target-write"),
    )

    with pytest.raises(RuntimeError, match="capability unavailable"):
        install_linux.apply_install(args)

    assert sequence == ["capability"]
    assert paths.config_file.exists()


def test_install_linux_supported_probe_precedes_every_target_write(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply")
    sequence = []
    real_mkdirs = install_linux._mkdirs
    real_write_text = install_linux._write_text

    def supported():
        sequence.append("capability")
        return {"required": True, "verified": True, "checks": []}

    def tracked_mkdirs(paths):
        sequence.append("target-mkdir")
        return real_mkdirs(paths)

    def tracked_write(*args, **kwargs):
        sequence.append("target-write")
        return real_write_text(*args, **kwargs)

    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        supported,
    )
    monkeypatch.setattr(install_linux, "_mkdirs", tracked_mkdirs)
    monkeypatch.setattr(install_linux, "_write_text", tracked_write)
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    install_linux.apply_install(args)

    assert sequence[0] == "capability"
    assert sequence.index("capability") < sequence.index("target-mkdir")
    assert sequence.index("capability") < sequence.index("target-write")


def test_install_linux_rejects_symlinked_encrypted_credential(tmp_path):
    _args(tmp_path)
    store = install_linux.ENCRYPTED_CREDENTIAL_STORE_DIR
    target = store / "opaque-target"
    target.write_bytes(b"encrypted-fixture")
    credential = store / install_linux.AGENT_APP_SECRET_CREDENTIAL
    credential.unlink()
    credential.symlink_to(target)

    with pytest.raises(RuntimeError, match="missing or invalid encrypted"):
        install_linux.verify_encrypted_credential_presence()


def test_install_linux_clean_apply_is_idempotent(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    first = install_linux.apply_install(args)
    tracked_paths = [
        paths.env_file,
        paths.launcher_path,
        *(Path(path) for path in first["writes"] if Path(path) != paths.config_file),
    ]
    first_digests = {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in tracked_paths
    }

    second = install_linux.apply_install(args)
    second_digests = {
        str(path): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in tracked_paths
    }

    assert second["writes"][str(paths.config_file)] == "verified_existing"
    assert second_digests == first_digests


def test_install_linux_human_plan_reports_shadow_key_without_value(
    tmp_path,
    capsys,
):
    source = tmp_path / "options-monitor.env"
    source.write_text(
        "OM_FEISHU_BOT_APP_SECRET=do-not-render-this-value\n",
        encoding="utf-8",
    )
    payload = install_linux.build_plan(_args(tmp_path))

    install_linux._print_plan(payload, as_json=False)

    output = capsys.readouterr().out
    assert "options_monitor_env:OM_FEISHU_BOT_APP_SECRET" in output
    assert "do-not-render-this-value" not in output


def test_install_linux_detects_canonical_and_legacy_plaintext_secret_keys_only(
    tmp_path,
):
    source = tmp_path / "options-monitor.env"
    source.write_text(
        "FEISHU_AGENT_APP_SECRET=source-agent-value\n"
        "FEISHU_BITABLE_APP_SECRET=source-legacy-value\n",
        encoding="utf-8",
    )
    args = _args(tmp_path)
    paths = install_linux.build_paths(args)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text(
        "FEISHU_LISTENER_APP_SECRET=target-listener-value\n"
        "FEISHU_CONVERSATION_APP_SECRET=target-legacy-value\n",
        encoding="utf-8",
    )
    paths.config_file.write_text(
        "feishu:\n  agent:\n    app_secret: yaml-secret-value\n",
        encoding="utf-8",
    )

    payload = install_linux.build_plan(args)

    assert payload["plaintext_feishu_shadows"]["detected"] == [
        {"location": "config_file", "key": "app_secret"},
        {
            "location": "options_monitor_env",
            "key": "FEISHU_AGENT_APP_SECRET",
        },
        {
            "location": "options_monitor_env",
            "key": "FEISHU_BITABLE_APP_SECRET",
        },
        {
            "location": "target_env",
            "key": "FEISHU_CONVERSATION_APP_SECRET",
        },
        {
            "location": "target_env",
            "key": "FEISHU_LISTENER_APP_SECRET",
        },
    ]
    rendered = str(payload)
    for secret in (
        "source-agent-value",
        "source-legacy-value",
        "target-listener-value",
        "target-legacy-value",
        "yaml-secret-value",
    ):
        assert secret not in rendered


def test_install_linux_root_apply_assigns_runtime_dirs_to_service_user(
    tmp_path,
    monkeypatch,
):
    paths = install_linux.build_paths(_args(tmp_path))
    paths.data_dir.mkdir(parents=True)
    paths.reports_dir.mkdir(parents=True)
    operation_db = paths.data_dir / "pm_operation_state.sqlite3"
    operation_db.write_text("", encoding="utf-8")
    commands = []
    monkeypatch.setattr(install_linux.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, check: commands.append(command),
    )

    rendered = install_linux._prepare_runtime_ownership(
        paths,
        run_user="portfolio",
    )

    assert ["chown", "portfolio", str(paths.data_dir)] in commands
    assert ["chown", "portfolio", str(paths.reports_dir)] in commands
    assert ["chown", "portfolio", str(operation_db)] in commands
    assert paths.data_dir.stat().st_mode & 0o777 == 0o750
    assert paths.reports_dir.stat().st_mode & 0o777 == 0o750
    assert rendered == [" ".join(command) for command in commands]


def test_install_linux_apply_reports_but_never_imports_legacy_feishu_values(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "options-monitor.env"
    source.write_text(
        "\n".join([
            "OM_FEISHU_BOT_APP_ID=cli_liukanshan",
            "OM_FEISHU_BOT_APP_SECRET=receipt_secret",
            "OM_FEISHU_BOT_USER_OPEN_ID=ou_user",
            "OPENAI_API_KEY=must_not_copy",
            "OM_ASSISTANT_API_KEY=must_not_copy_either",
            "",
        ]),
        encoding="utf-8",
    )
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    payload = install_linux.apply_install(args)
    rendered = paths.env_file.read_text(encoding="utf-8")

    assert payload["legacy_feishu_role_sources"] == {
        "source": str(source),
        "target": str(paths.env_file),
        "detected": [
            {"location": "options_monitor_env", "key": key}
            for key in sorted(install_linux.OPTIONS_MONITOR_FEISHU_KEYS)
        ],
        "copied": False,
        "values_read": False,
    }
    assert "OM_FEISHU_BOT_APP_ID" not in rendered
    assert "OM_FEISHU_BOT_USER_OPEN_ID" not in rendered
    assert "OM_FEISHU_BOT_APP_SECRET" not in rendered
    assert "receipt_secret" not in rendered
    assert "OPENAI_API_KEY" not in rendered
    assert "OM_ASSISTANT_API_KEY" not in rendered
    assert "receipt_secret" not in str(payload)
    assert payload["plaintext_feishu_shadows"] == {
        "detected": [
            {
                "location": "options_monitor_env",
                "key": "OM_FEISHU_BOT_APP_SECRET",
            }
        ],
        "requires_separate_cleanup": True,
    }


def test_install_linux_legacy_source_never_changes_existing_target_env(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "options-monitor.env"
    source.write_text(
        "OM_FEISHU_BOT_APP_ID=cli_new\n"
        "OM_FEISHU_BOT_APP_SECRET=secret_new\n",
        encoding="utf-8",
    )
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text(
        "# keep this comment\n"
        "KEEP_EXISTING=1\n"
        "OM_FEISHU_BOT_APP_ID=cli_old\n"
        "OM_FEISHU_BOT_APP_SECRET=secret_old\n"
        "OM_FEISHU_BOT_USER_OPEN_ID=ou_keep\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    payload = install_linux.apply_install(args)
    rendered = paths.env_file.read_text(encoding="utf-8")

    assert "# keep this comment\nKEEP_EXISTING=1\n" in rendered
    assert "OM_FEISHU_BOT_APP_ID=cli_old" in rendered
    assert "OM_FEISHU_BOT_APP_SECRET=secret_old" in rendered
    assert "secret_new" not in rendered
    assert "OM_FEISHU_BOT_USER_OPEN_ID=ou_keep" in rendered
    assert payload["legacy_feishu_role_sources"] == {
        "source": str(source),
        "target": str(paths.env_file),
        "detected": [
            {
                "location": "options_monitor_env",
                "key": "OM_FEISHU_BOT_APP_ID",
            },
            {
                "location": "options_monitor_env",
                "key": "OM_FEISHU_BOT_APP_SECRET",
            },
            {"location": "target_env", "key": "OM_FEISHU_BOT_APP_ID"},
            {"location": "target_env", "key": "OM_FEISHU_BOT_APP_SECRET"},
            {
                "location": "target_env",
                "key": "OM_FEISHU_BOT_USER_OPEN_ID",
            },
        ],
        "copied": False,
        "values_read": False,
    }
    assert "secret_old" not in str(payload)
    assert payload["plaintext_feishu_shadows"]["detected"] == [
        {
            "location": "options_monitor_env",
            "key": "OM_FEISHU_BOT_APP_SECRET",
        },
        {"location": "target_env", "key": "OM_FEISHU_BOT_APP_SECRET"},
    ]


def test_install_linux_missing_source_preserves_target_env_byte_for_byte(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    original = (
        "# production-only values\n"
        "KEEP_EXISTING=1\n"
        "OM_FEISHU_BOT_APP_ID=cli_keep\n"
        "OM_FEISHU_BOT_APP_SECRET=secret_keep\n"
        "OM_FEISHU_BOT_USER_OPEN_ID=ou_keep\n"
    )
    paths.env_file.write_text(original, encoding="utf-8")
    before_digest = hashlib.sha256(original.encode()).hexdigest()
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    payload = install_linux.apply_install(args)
    rendered = paths.env_file.read_text(encoding="utf-8")

    assert payload["legacy_feishu_role_sources"]["detected"] == [
        {"location": "target_env", "key": "OM_FEISHU_BOT_APP_ID"},
        {"location": "target_env", "key": "OM_FEISHU_BOT_APP_SECRET"},
        {"location": "target_env", "key": "OM_FEISHU_BOT_USER_OPEN_ID"},
    ]
    assert hashlib.sha256(rendered.encode()).hexdigest() == before_digest
    assert rendered == original


def test_install_linux_rejects_duplicate_target_env_before_other_writes(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.env_file.parent.mkdir(parents=True, exist_ok=True)
    paths.env_file.write_text("DUP=1\nDUP=2\n", encoding="utf-8")
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    try:
        install_linux.apply_install(args)
    except ValueError as exc:
        assert "duplicate target env key: DUP" in str(exc)
    else:
        raise AssertionError("expected duplicate target env to fail")

    assert paths.config_file.exists()
    assert paths.env_file.read_text(encoding="utf-8") == "DUP=1\nDUP=2\n"


def test_install_linux_rejects_duplicate_source_env_before_other_writes(tmp_path, monkeypatch):
    source = tmp_path / "options-monitor.env"
    source.write_text(
        "OM_FEISHU_BOT_APP_ID=first\n"
        "OM_FEISHU_BOT_APP_ID=second\n",
        encoding="utf-8",
    )
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    try:
        install_linux.apply_install(args)
    except ValueError as exc:
        assert "duplicate options-monitor env key: OM_FEISHU_BOT_APP_ID" in str(exc)
    else:
        raise AssertionError("expected duplicate source env to fail")

    assert paths.config_file.exists()
    assert not paths.env_file.exists()


def test_install_linux_service_units_use_versioned_wrapper_and_shared_lock(tmp_path):
    args = _args(tmp_path)
    paths = install_linux.build_paths(args)
    morning = install_linux.render_service_unit(paths, run_user="portfolio", mode="morning")
    evening = install_linux.render_service_unit(paths, run_user="portfolio", mode="evening")

    assert f"Environment=PORTFOLIO_PM_BIN={tmp_path / 'bin' / 'pm'}" in morning
    assert "PORTFOLIO_FUTU_SY_ENV_FILE" not in morning
    assert f"{install_linux.SCHEDULE_LOCK_FILE} {tmp_path / 'app' / 'scripts' / 'portfolio_scheduled_job.sh'} morning" in morning
    assert f"{install_linux.SCHEDULE_LOCK_FILE} {tmp_path / 'app' / 'scripts' / 'portfolio_scheduled_job.sh'} evening" in evening
    assert "--sync-futu-cash-mmf" not in morning
    assert "--sync-futu-cash-mmf" not in evening


def test_install_linux_timer_units_are_persistent_and_target_correct_services(tmp_path):
    morning = install_linux.render_timer_unit(
        on_calendar="Mon..Sat *-*-* 08:10:00 Asia/Shanghai",
        service_name=install_linux.SERVICE_NAME,
        description="morning",
    )
    evening = install_linux.render_timer_unit(
        on_calendar="Mon..Fri *-*-* 17:10:00 Asia/Shanghai",
        service_name=install_linux.EVENING_SERVICE_NAME,
        description="evening",
    )

    assert "OnCalendar=Mon..Sat *-*-* 08:10:00 Asia/Shanghai" in morning
    assert "Unit=portfolio-nav-daily.service" in morning
    assert "OnCalendar=Mon..Fri *-*-* 17:10:00 Asia/Shanghai" in evening
    assert "Unit=portfolio-futu-evening.service" in evening
    assert "Persistent=true" in morning
    assert "Persistent=true" in evening


def test_install_shell_help_is_available():
    result = subprocess.run(
        ["bash", "scripts/install.sh", "--help"],
        check=True,
        capture_output=True,
        text=True,
    )

    assert "portfolio-management installer" in result.stdout
    assert "--enable-timer" in result.stdout
    assert "--enable-api-service" in result.stdout
    assert "--enable-quality-timer" in result.stdout
    assert "--enable-holdings-event-listener" in result.stdout
    assert "receipt timers" in result.stdout
    assert "--sync-futu-cash-mmf" not in result.stdout
    assert "feishu.agent/feishu.listener" in result.stdout
    assert "pm-feishu-agent-app-secret" in result.stdout
    assert "pm-feishu-listener-app-secret" in result.stdout
    assert "installer never imports, copies from the source" in result.stdout
    assert "creates,\ndecrypts, or prints secret values" in result.stdout


def test_install_linux_direct_entrypoint_imports_runtime_contract_outside_repo_cwd(
    tmp_path,
):
    result = subprocess.run(
        [
            "python3.12",
            str(install_linux.REPO_ROOT / "scripts" / "install_linux.py"),
            "--help",
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )

    assert "Install portfolio-management Linux systemd assets" in result.stdout
    assert install_linux.AGENT_APP_SECRET_CREDENTIAL == (
        "pm-feishu-agent-app-secret"
    )
    assert install_linux.LISTENER_APP_SECRET_CREDENTIAL == (
        "pm-feishu-listener-app-secret"
    )
    assert install_linux.LYNX_API_TOKEN_CREDENTIAL == "pm-lynx-api-token"


def _parse_systemd_unit(unit_text: str) -> dict[str, list[tuple[str, str]]]:
    sections: dict[str, list[tuple[str, str]]] = {}
    current: str | None = None
    for raw_line in unit_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, [])
            continue
        assert current is not None, f"directive outside section: {line!r}"
        assert "=" in line, f"invalid systemd directive: {line!r}"
        key, value = line.split("=", 1)
        assert key.strip() and value.strip(), f"empty key/value: {line!r}"
        sections[current].append((key.strip(), value.strip()))
    return sections


def test_install_linux_sqlite_backup_units_and_independent_enablement(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply", "--enable-sqlite-backup-timer")
    paths = install_linux.build_paths(args)
    paths.config_file.write_text(
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: true\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "  listener:\n"
        "    app_id: cli_listener\n",
        encoding="utf-8",
    )
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    payload = install_linux.apply_install(args)
    service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    service_text = service_path.read_text(encoding="utf-8")
    timer_text = timer_path.read_text(encoding="utf-8")

    service_sections = _parse_systemd_unit(service_text)
    timer_sections = _parse_systemd_unit(timer_text)
    assert set(service_sections) == {"Unit", "Service"}
    assert set(timer_sections) == {"Unit", "Timer", "Install"}
    assert "LoadCredentialEncrypted=" not in service_text
    assert "PM_REQUIRE_SECURE_FEISHU_CREDENTIALS" not in service_text
    assert "Environment=PM_BACKUP_QUIESCE_MODE=online" in service_text
    assert "Environment=PM_BACKUP_TIMEOUT=30" in service_text
    assert (
        f"ExecStart=/usr/bin/flock -n {install_linux.SQLITE_BACKUP_LOCK_FILE} "
        f"{paths.app_dir / 'scripts' / 'portfolio_scheduled_job.sh'} sqlite-backup"
    ) in service_text
    assert "RuntimeMaxSec=300" in service_text
    assert "OnCalendar=*-*-* 03:30:00 Asia/Shanghai" in timer_text
    assert f"Unit={install_linux.SQLITE_BACKUP_SERVICE_NAME}" in timer_text
    assert "Persistent=true" in timer_text
    assert payload["systemd"]["enable_sqlite_backup_timer"] is True
    assert payload["systemd"]["sqlite_backup"]["timer"] == install_linux.SQLITE_BACKUP_TIMER_NAME
    assert payload["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "online"
    assert payload["systemd"]["sqlite_backup"]["online_quiesce_enabled"] is True
    assert commands == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "start", install_linux.FEISHU_PREFLIGHT_SERVICE_NAME],
        ["systemctl", "enable", "--now", install_linux.SQLITE_BACKUP_TIMER_NAME],
    ]


def test_install_linux_lynx_api_credentials_and_plaintext_rejection(tmp_path, monkeypatch):
    cred_store = tmp_path / "credstore-lynx"
    cred_store.mkdir(parents=True)
    for name in (
        install_linux.AGENT_APP_SECRET_CREDENTIAL,
        install_linux.LISTENER_APP_SECRET_CREDENTIAL,
        install_linux.LYNX_API_TOKEN_CREDENTIAL,
        install_linux.LYNX_API_READ_TOKEN_CREDENTIAL,
    ):
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-lynx-api",
        "--include-lynx-read-token",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "service:\n"
        "  lynx_api:\n"
        "    enabled: true\n"
        "    bind_host: 100.64.0.10\n"
        "    bind_port: 8766\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "  listener:\n"
        "    app_id: cli_listener\n",
        encoding="utf-8",
    )

    payload = install_linux.apply_install(args)
    api_unit = (paths.systemd_dir / install_linux.API_SERVICE_NAME).read_text(encoding="utf-8")
    sections = _parse_systemd_unit(api_unit)
    assert set(sections) == {"Unit", "Service", "Install"}
    grants = {
        value for key, value in sections["Service"] if key == "LoadCredentialEncrypted"
    }
    assert grants == {
        install_linux.AGENT_APP_SECRET_CREDENTIAL,
        install_linux.LYNX_API_TOKEN_CREDENTIAL,
        install_linux.LYNX_API_READ_TOKEN_CREDENTIAL,
    }
    assert "--allow-remote" not in api_unit
    assert payload["systemd"]["lynx_credentials"] == {
        "enabled": True,
        "credential_names": [
            install_linux.LYNX_API_TOKEN_CREDENTIAL,
            install_linux.LYNX_API_READ_TOKEN_CREDENTIAL,
        ],
    }

    # Plaintext Lynx token in config.yaml must be rejected without echoing the secret.
    paths.config_file.write_text(
        "service:\n"
        "  lynx_api:\n"
        "    enabled: true\n"
        "    token: top-secret-lynx-token-do-not-echo\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "  listener:\n"
        "    app_id: cli_listener\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="plaintext token") as exc:
        install_linux.apply_install(args)
    assert "top-secret-lynx-token-do-not-echo" not in str(exc.value)


def test_install_linux_sqlite_mode_disables_listener_and_drops_unused_feishu_creds(
    tmp_path,
    monkeypatch,
):
    cred_store = tmp_path / "credstore-sqlite"
    cred_store.mkdir(parents=True)
    (cred_store / install_linux.LYNX_API_TOKEN_CREDENTIAL).write_bytes(b"encrypted-lynx")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    commands = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _sqlite_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    args = _sqlite_args("--enable-lynx-api")
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  lynx_api:\n"
        "    enabled: true\n"
        "    bind_host: 100.64.0.10\n",
        encoding="utf-8",
    )

    # Enabling the Feishu Bitable listener on SQLite must fail closed.
    with pytest.raises(RuntimeError, match="cannot be enabled when storage.backend=sqlite"):
        install_linux.apply_install(_sqlite_args("--enable-holdings-event-listener"))

    payload = install_linux.apply_install(args)
    assert payload["storage_backend"] == "sqlite"
    assert payload["systemd"]["feishu_role_mapping"]["required_keys"] == []
    api_unit = (paths.systemd_dir / install_linux.API_SERVICE_NAME).read_text(encoding="utf-8")
    preflight_unit = (
        paths.systemd_dir / install_linux.FEISHU_PREFLIGHT_SERVICE_NAME
    ).read_text(encoding="utf-8")
    morning_unit = (paths.systemd_dir / install_linux.SERVICE_NAME).read_text(encoding="utf-8")

    assert f"LoadCredentialEncrypted={install_linux.LYNX_API_TOKEN_CREDENTIAL}" in api_unit
    assert install_linux.AGENT_APP_SECRET_CREDENTIAL not in api_unit
    assert install_linux.LISTENER_APP_SECRET_CREDENTIAL not in preflight_unit
    assert "events status" not in preflight_unit
    assert "config doctor --json" in preflight_unit
    assert "LoadCredentialEncrypted=" not in morning_unit


def test_install_linux_root_apply_chowns_all_three_sqlite_databases(tmp_path, monkeypatch):
    args = _args(tmp_path)
    paths = install_linux.build_paths(args)
    paths.data_dir.mkdir(parents=True)
    paths.reports_dir.mkdir(parents=True)
    created = []
    for db_name in ("pm_operation_state.sqlite3", "portfolio.sqlite3", "cash_flow_effects.sqlite3"):
        db_file = paths.data_dir / db_name
        db_file.write_text("", encoding="utf-8")
        wal_file = Path(f"{db_file}-wal")
        wal_file.write_text("", encoding="utf-8")
        created.extend([db_file, wal_file])

    commands = []
    monkeypatch.setattr(install_linux.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, check: commands.append(command),
    )

    install_linux._prepare_runtime_ownership(paths, run_user="portfolio")
    for path in created:
        assert ["chown", "portfolio", str(path)] in commands


def test_service_units_include_sqlite_backup_and_receipt_dispatch():
    from src.maintenance import service_units as units

    assert units.SQLITE_BACKUP_SERVICE_NAME == "portfolio-sqlite-backup.service"
    assert units.SQLITE_BACKUP_TIMER_NAME == "portfolio-sqlite-backup.timer"
    assert units.SQLITE_BACKUP_LOCK_FILE == "/var/lock/portfolio-management-sqlite-backup.lock"
    assert units.SQLITE_BACKUP_TIMER_NAME in units.OPTIONAL_TIMERS
    assert units.SQLITE_BACKUP_TIMER_NAME not in units.TIMERS
    assert units.RECEIPT_TIMER_NAME in units.TIMERS
    assert units.SQLITE_BACKUP_SERVICE_NAME in units.OPTIONAL_JOBS
    assert units.SQLITE_BACKUP_SERVICE_NAME not in units.JOBS
    assert units.RECEIPT_SERVICE_NAME in units.JOBS
    assert units.SQLITE_BACKUP_LOCK_FILE in units.OPTIONAL_JOB_LOCKS
    assert units.SQLITE_BACKUP_LOCK_FILE not in units.JOB_LOCKS
    assert units.RECEIPT_LOCK_FILE in units.JOB_LOCKS


@pytest.mark.parametrize(
    "case_name,yaml_body,env_body,extra_flags,expected_location_key,secret_value",
    [
        (
            "disabled_yaml_primary",
            "service:\n  lynx_api:\n    enabled: false\n    token: secret-disabled-yaml-primary\n",
            None,
            (),
            "config_file:service.lynx_api.token",
            "secret-disabled-yaml-primary",
        ),
        (
            "disabled_yaml_read_secondary",
            "service:\n  lynx_api:\n    enabled: false\n    read_secondary_token: secret-disabled-read-sec\n",
            None,
            (),
            "config_file:service.lynx_api.read_secondary_token",
            "secret-disabled-read-sec",
        ),
        (
            "disabled_target_env_secondary",
            "service:\n  lynx_api:\n    enabled: false\n",
            "PM_LYNX_API_SECONDARY_TOKEN=secret-env-secondary-rot\n",
            (),
            "target_env:PM_LYNX_API_SECONDARY_TOKEN",
            "secret-env-secondary-rot",
        ),
        (
            "enabled_target_env_read_token",
            "service:\n  lynx_api:\n    enabled: true\n",
            "PM_LYNX_API_READ_TOKEN=\"secret-env-read-tok\"\n",
            ("--enable-lynx-api",),
            "target_env:PM_LYNX_API_READ_TOKEN",
            "secret-env-read-tok",
        ),
        (
            "enabled_target_env_read_secondary",
            "service:\n  lynx_api:\n    enabled: true\n",
            "PM_LYNX_API_READ_SECONDARY_TOKEN='secret-env-read-sec'\n",
            ("--enable-lynx-api",),
            "target_env:PM_LYNX_API_READ_SECONDARY_TOKEN",
            "secret-env-read-sec",
        ),
    ],
)
def test_install_linux_rejects_plaintext_lynx_tokens_unconditionally_before_writes(
    tmp_path,
    monkeypatch,
    case_name,
    yaml_body,
    env_body,
    extra_flags,
    expected_location_key,
    secret_value,
):
    cred_store = tmp_path / f"credstore-{case_name}"
    cred_store.mkdir(parents=True)
    for name in (
        *install_linux.FEISHU_CREDENTIAL_NAMES,
        *install_linux.LYNX_CREDENTIAL_NAMES,
    ):
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        *extra_flags,
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        yaml_body
        + "feishu:\n"
        + "  agent:\n"
        + "    app_id: cli_agent\n"
        + "    open_id: ou_operator\n"
        + "  listener:\n"
        + "    app_id: cli_listener\n",
        encoding="utf-8",
    )
    if env_body is not None:
        paths.env_file.write_text(env_body, encoding="utf-8")

    # Dry-run plan reports key location/name only and never leaks secret value.
    plan = install_linux.build_plan(args)
    assert plan["plaintext_lynx_shadows"]["detected"]
    assert secret_value not in str(plan)

    writes_called = []
    systemctl_called = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: writes_called.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: writes_called.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: systemctl_called.append(command),
    )

    with pytest.raises(RuntimeError, match="plaintext token") as exc:
        install_linux.apply_install(args)

    assert expected_location_key in str(exc.value)
    assert secret_value not in str(exc.value)
    assert writes_called == []
    assert systemctl_called == []


@pytest.mark.parametrize(
    "case_name,yaml_body,env_body,expected_location_key",
    [
        (
            "empty_yaml_token",
            "service:\n  lynx_api:\n    enabled: false\n    token: ''\n",
            None,
            "config_file:service.lynx_api.token",
        ),
        (
            "whitespace_yaml_secondary",
            "service:\n  lynx_api:\n    enabled: true\n    secondary_token: '   '\n",
            None,
            "config_file:service.lynx_api.secondary_token",
        ),
        (
            "null_yaml_read_token",
            "service:\n  lynx_api:\n    enabled: true\n    read_token: null\n",
            None,
            "config_file:service.lynx_api.read_token",
        ),
        (
            "empty_list_yaml_tokens",
            "service:\n  lynx_api:\n    enabled: false\n    tokens: []\n",
            None,
            "config_file:service.lynx_api.tokens",
        ),
        (
            "empty_list_yaml_read_tokens",
            "service:\n  lynx_api:\n    enabled: false\n    read_tokens: []\n",
            None,
            "config_file:service.lynx_api.read_tokens",
        ),
        (
            "flat_empty_yaml_token",
            "service.lynx_api.token: ''\n",
            None,
            "config_file:service.lynx_api.token",
        ),
        (
            "empty_env_primary_token",
            "service:\n  lynx_api:\n    enabled: false\n",
            "PM_LYNX_API_TOKEN=\n",
            "target_env:PM_LYNX_API_TOKEN",
        ),
        (
            "empty_env_secondary_token",
            "service:\n  lynx_api:\n    enabled: true\n",
            "PM_LYNX_API_SECONDARY_TOKEN=\"\"\n",
            "target_env:PM_LYNX_API_SECONDARY_TOKEN",
        ),
        (
            "whitespace_env_read_token",
            "service:\n  lynx_api:\n    enabled: false\n",
            "PM_LYNX_API_READ_TOKEN='   '\n",
            "target_env:PM_LYNX_API_READ_TOKEN",
        ),
    ],
)
def test_install_linux_rejects_empty_lynx_token_placeholders_before_writes(
    tmp_path,
    monkeypatch,
    case_name,
    yaml_body,
    env_body,
    expected_location_key,
):
    cred_store = tmp_path / f"credstore-empty-{case_name}"
    cred_store.mkdir(parents=True)
    for name in (
        *install_linux.FEISHU_CREDENTIAL_NAMES,
        *install_linux.LYNX_CREDENTIAL_NAMES,
    ):
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        yaml_body
        + "feishu:\n"
        + "  agent:\n"
        + "    app_id: cli_agent\n"
        + "    open_id: ou_operator\n"
        + "  listener:\n"
        + "    app_id: cli_listener\n",
        encoding="utf-8",
    )
    if env_body is not None:
        paths.env_file.write_text(env_body, encoding="utf-8")

    plan = install_linux.build_plan(args)
    assert plan["plaintext_lynx_shadows"]["detected"]

    writes_called = []
    systemctl_called = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: writes_called.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: writes_called.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: systemctl_called.append(command),
    )

    with pytest.raises(RuntimeError, match="plaintext token") as exc:
        install_linux.apply_install(args)
    assert expected_location_key in str(exc.value)
    assert writes_called == []
    assert systemctl_called == []


def test_install_linux_accepts_lynx_config_when_token_keys_are_omitted(tmp_path, monkeypatch):
    args = _args(tmp_path, "--apply")
    paths = install_linux.build_paths(args)
    paths.config_file.write_text(
        "service:\n"
        "  lynx_api:\n"
        "    enabled: false\n"
        "    bind_host: ''\n"
        "    bind_port: 8766\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "  listener:\n"
        "    app_id: cli_listener\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    plan = install_linux.build_plan(args)
    assert plan["plaintext_lynx_shadows"]["detected"] == []
    payload = install_linux.apply_install(args)
    assert payload["success"] is True


def test_install_linux_respects_target_env_overrides_and_ignores_installer_env(
    tmp_path,
    monkeypatch,
):
    cred_store = tmp_path / "credstore-env-overrides"
    cred_store.mkdir(parents=True)
    for name in (
        install_linux.AGENT_APP_SECRET_CREDENTIAL,
        install_linux.LYNX_API_TOKEN_CREDENTIAL,
    ):
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    # Contaminate installer process env to ensure install_linux never reads os.environ for target flags.
    monkeypatch.setenv("PM_STORAGE_BACKEND", "feishu")
    monkeypatch.setenv("PM_FEISHU_NOTIFICATIONS_ENABLED", "false")
    monkeypatch.setenv("PM_LYNX_API_ENABLED", "false")

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n",
        encoding="utf-8",
    )
    paths.env_file.write_text(
        "PM_FEISHU_NOTIFICATIONS_ENABLED=true\n"
        "PM_LYNX_API_ENABLED=true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    plan = install_linux.build_plan(args)
    assert plan["storage_backend"] == "sqlite"
    assert plan["systemd"]["feishu_credentials"]["credential_names"] == [
        install_linux.AGENT_APP_SECRET_CREDENTIAL
    ]
    assert plan["systemd"]["lynx_credentials"] == {
        "enabled": True,
        "credential_names": [install_linux.LYNX_API_TOKEN_CREDENTIAL],
    }

    payload = install_linux.apply_install(args)
    assert payload["success"] is True
    api_unit = (paths.systemd_dir / install_linux.API_SERVICE_NAME).read_text(encoding="utf-8")
    preflight_unit = (
        paths.systemd_dir / install_linux.FEISHU_PREFLIGHT_SERVICE_NAME
    ).read_text(encoding="utf-8")
    assert f"LoadCredentialEncrypted={install_linux.AGENT_APP_SECRET_CREDENTIAL}" in api_unit
    assert f"LoadCredentialEncrypted={install_linux.LYNX_API_TOKEN_CREDENTIAL}" in api_unit
    assert f"LoadCredentialEncrypted={install_linux.AGENT_APP_SECRET_CREDENTIAL}" in preflight_unit
    assert f"LoadCredentialEncrypted={install_linux.LYNX_API_TOKEN_CREDENTIAL}" in preflight_unit
    assert "config doctor --require-secure-feishu --json" in preflight_unit
    assert "events status" not in preflight_unit


def test_install_linux_target_env_storage_backend_override_and_invalid_override_rejection(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    args = _make_args()
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    # YAML defaults to feishu, but target env overrides to sqlite!
    paths.config_file.write_text("storage:\n  backend: feishu\n", encoding="utf-8")
    paths.env_file.write_text("PM_STORAGE_BACKEND=sqlite\n", encoding="utf-8")

    # Enabling Feishu listener must fail closed because effective backend from target_env is sqlite.
    with pytest.raises(RuntimeError, match="cannot be enabled when storage.backend=sqlite"):
        install_linux.apply_install(_make_args("--enable-holdings-event-listener"))

    payload = install_linux.apply_install(args)
    assert payload["storage_backend"] == "sqlite"
    assert payload["systemd"]["feishu_credentials"]["credential_names"] == []
    preflight_unit = (
        paths.systemd_dir / install_linux.FEISHU_PREFLIGHT_SERVICE_NAME
    ).read_text(encoding="utf-8")
    assert "events status" not in preflight_unit
    assert "config doctor --json" in preflight_unit

    # Whitespace-only or invalid overrides in target env fail closed before writes.
    paths.env_file.write_text('PM_STORAGE_BACKEND="   "\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="unsupported storage.backend"):
        install_linux.apply_install(args)

    paths.env_file.write_text("PM_LYNX_API_ENABLED=definitely-not-a-bool\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="invalid boolean"):
        install_linux.apply_install(args)


@pytest.mark.parametrize(
    "case_name,redirect_yaml_body,secret_marker",
    [
        (
            "lynx_enabled_plaintext_primary",
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    token: hidden-redirect-primary\n",
            "hidden-redirect-primary",
        ),
        (
            "lynx_disabled_plaintext_secondary",
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: false\n    secondary_token: hidden-redirect-secondary\n",
            "hidden-redirect-secondary",
        ),
        (
            "lynx_disabled_plaintext_read_secondary",
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: false\n    read_secondary_token: hidden-redirect-read-sec\n",
            "hidden-redirect-read-sec",
        ),
    ],
)
def test_install_linux_rejects_conflicting_target_env_portfolio_config_file_before_writes(
    tmp_path,
    monkeypatch,
    case_name,
    redirect_yaml_body,
    secret_marker,
):
    cred_store = tmp_path / f"credstore-cfg-conflict-{case_name}"
    cred_store.mkdir(parents=True)
    for name in (
        *install_linux.FEISHU_CREDENTIAL_NAMES,
        *install_linux.LYNX_CREDENTIAL_NAMES,
    ):
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )

    config_a = tmp_path / "etc" / "config-a.yaml"
    config_b = tmp_path / "etc" / "config-b.yaml"
    config_a.parent.mkdir(parents=True, exist_ok=True)
    config_a.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  lynx_api:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    config_b.write_text(redirect_yaml_body, encoding="utf-8")

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--config-file", str(config_a),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
    ])
    paths = install_linux.build_paths(args)
    paths.env_file.write_text(f"PORTFOLIO_CONFIG_FILE={config_b}\n", encoding="utf-8")

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(RuntimeError, match="target_env:PORTFOLIO_CONFIG_FILE") as plan_exc:
        install_linux.build_plan(args)
    assert secret_marker not in str(plan_exc.value)
    assert str(config_b) not in str(plan_exc.value)

    with pytest.raises(RuntimeError, match="target_env:PORTFOLIO_CONFIG_FILE") as apply_exc:
        install_linux.apply_install(args)
    assert secret_marker not in str(apply_exc.value)
    assert str(config_b) not in str(apply_exc.value)
    assert side_effects == []

    # Empty PORTFOLIO_CONFIG_FILE override in target env is also rejected before writes.
    paths.env_file.write_text("PORTFOLIO_CONFIG_FILE=\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="target_env:PORTFOLIO_CONFIG_FILE"):
        install_linux.build_plan(args)
    with pytest.raises(RuntimeError, match="target_env:PORTFOLIO_CONFIG_FILE"):
        install_linux.apply_install(args)
    assert side_effects == []


def test_install_linux_allows_matching_target_env_portfolio_config_file_and_checks_its_yaml(
    tmp_path,
    monkeypatch,
):
    cred_store = tmp_path / "credstore-same-cfg"
    cred_store.mkdir(parents=True)
    for name in install_linux.LYNX_CREDENTIAL_NAMES:
        (cred_store / name).write_bytes(b"encrypted-fixture")
    monkeypatch.setattr(install_linux, "ENCRYPTED_CREDENTIAL_STORE_DIR", cred_store)
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    config_file = tmp_path / "etc" / "config.yaml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  lynx_api:\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    symlink_cfg = tmp_path / "etc" / "config-link.yaml"
    symlink_cfg.symlink_to(config_file)

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--config-file", str(config_file),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
    ])
    paths = install_linux.build_paths(args)
    paths.env_file.write_text(f'PORTFOLIO_CONFIG_FILE="{symlink_cfg}"\n', encoding="utf-8")

    plan = install_linux.build_plan(args)
    assert plan["systemd"]["lynx_credentials"]["enabled"] is True
    payload = install_linux.apply_install(args)
    assert payload["success"] is True


def test_install_linux_sqlite_backup_online_timer_requires_backup_quiesce_enabled(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    base_args = _make_args()
    paths = install_linux.build_paths(base_args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    # 1. Enabling online timer when backup_quiesce.enabled=false fails before any write or systemctl.
    with pytest.raises(RuntimeError, match="service.backup_quiesce.enabled is false"):
        install_linux.apply_install(_make_args("--enable-sqlite-backup-timer"))
    assert side_effects == []

    # 2. Target env overriding PM_BACKUP_QUIESCE_MODE=online defeats CLI maintenance mode when quiesce is off.
    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=online\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="service.backup_quiesce.enabled is false"):
        install_linux.apply_install(
            _make_args("--enable-sqlite-backup-timer", "--sqlite-backup-quiesce-mode", "maintenance")
        )
    assert side_effects == []

    # 3. Target env overriding PM_BACKUP_ONLINE_QUIESCE_ENABLED=false defeats YAML enabled=true.
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: true\n",
        encoding="utf-8",
    )
    paths.env_file.write_text("PM_BACKUP_ONLINE_QUIESCE_ENABLED=false\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="service.backup_quiesce.enabled is false"):
        install_linux.apply_install(_make_args("--enable-sqlite-backup-timer"))
    assert side_effects == []

    # 4. Invalid PM_BACKUP_QUIESCE_MODE in target env fails closed in both plan and apply.
    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=bogus\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="PM_BACKUP_QUIESCE_MODE"):
        install_linux.build_plan(_make_args())
    with pytest.raises(RuntimeError, match="PM_BACKUP_QUIESCE_MODE"):
        install_linux.apply_install(_make_args())
    assert side_effects == []

    # Restore real writes/mkdirs for positive cases below.
    monkeypatch.undo()
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda calendar_specs, **kwargs: {
            "verified": True,
            "skipped": False,
            "checked_fields": sorted(calendar_specs),
        },
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: false\n",
        encoding="utf-8",
    )
    paths.env_file.unlink(missing_ok=True)

    # 5. Render-only (--apply without --enable-sqlite-backup-timer) remains allowed when quiesce is off.
    render_only = install_linux.apply_install(_make_args())
    assert render_only["success"] is True
    assert render_only["systemd"]["sqlite_backup"]["online_quiesce_enabled"] is False

    # 6. Explicit maintenance mode (--sqlite-backup-quiesce-mode maintenance) is allowed when quiesce is off.
    maint_res = install_linux.apply_install(
        _make_args("--enable-sqlite-backup-timer", "--sqlite-backup-quiesce-mode", "maintenance")
    )
    assert maint_res["success"] is True
    assert maint_res["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"

    # 7. Target env PM_BACKUP_QUIESCE_MODE=maintenance allows enabling timer when quiesce is off.
    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=maintenance\n", encoding="utf-8")
    env_maint_res = install_linux.apply_install(_make_args("--enable-sqlite-backup-timer"))
    assert env_maint_res["success"] is True
    assert env_maint_res["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"

    # 8. Target env PM_BACKUP_ONLINE_QUIESCE_ENABLED=true enables online timer when explicitly requested
    # (while omitting --sqlite-backup-quiesce-mode preserves the installed maintenance mode from step 6).
    paths.env_file.write_text("PM_BACKUP_ONLINE_QUIESCE_ENABLED=true\n", encoding="utf-8")
    preserved_res = install_linux.apply_install(_make_args("--enable-sqlite-backup-timer"))
    assert preserved_res["success"] is True
    assert preserved_res["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"

    env_online_res = install_linux.apply_install(
        _make_args("--enable-sqlite-backup-timer", "--sqlite-backup-quiesce-mode", "online")
    )
    assert env_online_res["success"] is True
    assert env_online_res["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "online"
    assert env_online_res["systemd"]["sqlite_backup"]["online_quiesce_enabled"] is True


def test_install_linux_rejects_negative_backup_timeout_and_invalid_params_before_any_writes(
    tmp_path,
    monkeypatch,
):
    args = _args(tmp_path, "--apply", "--sqlite-backup-timeout", "-1")

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(ValueError, match="non-negative"):
        install_linux.build_plan(args)
    with pytest.raises(ValueError, match="non-negative"):
        install_linux.apply_install(args)
    assert side_effects == []

    # Invalid calendar / newline injection is also rejected before any write.
    bad_cal_args = _args(tmp_path, "--apply", "--sqlite-backup-on-calendar", "daily\nExecStart=/bin/evil")
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.build_plan(bad_cal_args)
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.apply_install(bad_cal_args)
    assert side_effects == []

    # Timeout 0 remains valid in both plan and apply.
    monkeypatch.undo()
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda calendar_specs, **kwargs: {
            "verified": True,
            "skipped": False,
            "checked_fields": sorted(calendar_specs),
        },
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)
    zero_args = _args(tmp_path, "--apply", "--sqlite-backup-timeout", "0")
    zero_plan = install_linux.build_plan(zero_args)
    assert zero_plan["systemd"]["sqlite_backup"]["timeout"] == 0
    assert zero_plan["systemd"]["sqlite_backup"]["effective_timeout"] == 0
    zero_apply = install_linux.apply_install(zero_args)
    assert zero_apply["success"] is True
    backup_unit = (
        install_linux.build_paths(zero_args).systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    ).read_text(encoding="utf-8")
    assert "Environment=PM_BACKUP_TIMEOUT=0" in backup_unit


def _parse_systemd_unit_effective_env(unit_text: str) -> dict[str, str]:
    """Simulate systemd [Service] env loading: Environment= applied first, then EnvironmentFile= overrides."""
    env: dict[str, str] = {}
    env_files: list[Path] = []
    for raw_line in unit_text.splitlines():
        line = raw_line.strip()
        if line.startswith("Environment="):
            assignment = line[len("Environment="):]
            if len(assignment) >= 2 and assignment[0] == '"' and assignment[-1] == '"':
                assignment = assignment[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            key, val = assignment.split("=", 1)
            env[key] = val
        elif line.startswith("EnvironmentFile="):
            env_files.append(Path(line[len("EnvironmentFile="):].strip()))
    for env_file in env_files:
        if not env_file.is_file():
            continue
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
                continue
            key, val = stripped.split("=", 1)
            env[key.strip()] = install_linux._unquote_env_value(val)
    return env


def test_install_linux_binds_verified_config_path_in_api_and_jobs_when_env_file_omits_it(
    tmp_path,
    monkeypatch,
):
    from src import config as app_config

    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True)
    # Decoy config inside app_dir with conflicting backend/quiesce to catch any fallback drift.
    (app_dir / "config.yaml").write_text(
        "storage:\n  backend: feishu\nservice:\n  backup_quiesce:\n    enabled: false\n",
        encoding="utf-8",
    )

    etc_dir = tmp_path / "etc"
    etc_dir.mkdir(parents=True)
    external_cfg = etc_dir / "custom-config.yaml"
    external_cfg.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: true\n",
        encoding="utf-8",
    )
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(app_dir),
        "--config-dir", str(etc_dir),
        "--config-file", str(external_cfg),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
    ])
    paths = install_linux.build_paths(args)
    # Existing EnvironmentFile omits PORTFOLIO_CONFIG_FILE completely.
    paths.env_file.write_text(f"PM_DATA_DIR={paths.data_dir}\n", encoding="utf-8")

    payload = install_linux.apply_install(args)
    assert payload["success"] is True

    unit_names = (
        install_linux.API_SERVICE_NAME,
        install_linux.FEISHU_PREFLIGHT_SERVICE_NAME,
        install_linux.SERVICE_NAME,
        install_linux.SQLITE_BACKUP_SERVICE_NAME,
    )
    for unit_name in unit_names:
        unit_text = (paths.systemd_dir / unit_name).read_text(encoding="utf-8")
        cfg_line = f"Environment=PORTFOLIO_CONFIG_FILE={external_cfg.resolve()}"
        assert cfg_line in unit_text
        assert unit_text.index(cfg_line) < unit_text.index(f"EnvironmentFile={paths.env_file}")
        effective_env = _parse_systemd_unit_effective_env(unit_text)
        assert Path(effective_env["PORTFOLIO_CONFIG_FILE"]).resolve() == external_cfg.resolve()

        # Verify actual runtime src.config resolves the exact inspected YAML under each unit's env.
        monkeypatch.setattr(app_config, "_CONFIG_FILE", app_dir / "config.yaml")
        monkeypatch.setattr(app_config, "_cached_config", None)
        monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", effective_env["PORTFOLIO_CONFIG_FILE"])
        monkeypatch.delenv("PM_STORAGE_BACKEND", raising=False)
        monkeypatch.delenv("PM_BACKUP_ONLINE_QUIESCE_ENABLED", raising=False)
        app_config.reload_config()
        assert app_config.get_config_file().resolve() == external_cfg.resolve()
        assert app_config.get_storage_backend() == "sqlite"
        assert app_config.get_backup_online_quiesce_enabled() is True
    app_config._cached_config = None

    # Symlink PORTFOLIO_CONFIG_FILE in existing env still overrides unit default while targeting the same file.
    symlink_cfg = etc_dir / "config-link.yaml"
    symlink_cfg.symlink_to(external_cfg)
    paths.env_file.write_text(
        f'PM_DATA_DIR={paths.data_dir}\nPORTFOLIO_CONFIG_FILE="{symlink_cfg}"\n',
        encoding="utf-8",
    )
    res_symlink = install_linux.apply_install(args)
    assert res_symlink["success"] is True
    api_unit = (paths.systemd_dir / install_linux.API_SERVICE_NAME).read_text(encoding="utf-8")
    symlink_env = _parse_systemd_unit_effective_env(api_unit)
    assert symlink_env["PORTFOLIO_CONFIG_FILE"] == str(symlink_cfg)
    assert Path(symlink_env["PORTFOLIO_CONFIG_FILE"]).resolve() == external_cfg.resolve()


@pytest.mark.parametrize(
    "yaml_body,expected_key",
    [
        (
            "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
            "service.backup_quiesce.enabled: true\n",
            "service.backup_quiesce.enabled",
        ),
        (
            "storage.backend: sqlite\n",
            "storage.backend",
        ),
        (
            "storage:\n  backend: sqlite\nnotifications.feishu.enabled: false\n",
            "notifications.feishu.enabled",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api.enabled: true\n",
            "service.lynx_api.enabled",
        ),
        (
            "storage:\n  backend: sqlite\nservice.backup_quiesce:\n  enabled: true\n",
            "service.backup_quiesce.enabled",
        ),
    ],
)
def test_install_linux_rejects_flat_dotted_deployment_yaml_keys_matching_runtime(
    tmp_path,
    monkeypatch,
    yaml_body,
    expected_key,
):
    from src import config as app_config

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-sqlite-backup-timer",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(yaml_body, encoding="utf-8")

    # Confirm runtime src.config itself ignores flat dotted keys (does not flip defaults).
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(paths.config_file))
    for env_k in (
        "PM_STORAGE_BACKEND",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_LYNX_API_ENABLED",
        "PM_BACKUP_ONLINE_QUIESCE_ENABLED",
    ):
        monkeypatch.delenv(env_k, raising=False)
    app_config.reload_config()
    if expected_key == "storage.backend":
        assert app_config.get_storage_backend() == "feishu"
    if expected_key == "service.backup_quiesce.enabled":
        assert app_config.get_backup_online_quiesce_enabled() is False
    if expected_key == "service.lynx_api.enabled":
        assert app_config.get_lynx_api_enabled() is False
    app_config._cached_config = None

    parsed = yaml.safe_load(yaml_body)
    assert install_linux._yaml_nested_value(parsed, *expected_key.split(".")) is None

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(RuntimeError, match="unsupported dotted YAML key"):
        install_linux.build_plan(args)
    with pytest.raises(RuntimeError, match="unsupported dotted YAML key"):
        install_linux.apply_install(args)
    assert side_effects == []


@pytest.mark.parametrize(
    "bad_env_line",
    [
        "PM_BACKUP_QUIESCE_MODE=\n",
        'PM_BACKUP_QUIESCE_MODE="   "\n',
        "PM_BACKUP_QUIESCE_MODE=MAINTENANCE\n",
        "PM_BACKUP_QUIESCE_MODE=ONLINE\n",
        'PM_BACKUP_QUIESCE_MODE=" maintenance "\n',
    ],
)
def test_install_linux_rejects_empty_or_noncanonical_backup_quiesce_mode_in_target_env(
    tmp_path,
    monkeypatch,
    bad_env_line,
):
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-sqlite-backup-timer",
        "--sqlite-backup-quiesce-mode", "maintenance",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: false\n",
        encoding="utf-8",
    )
    paths.env_file.write_text(bad_env_line, encoding="utf-8")

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(RuntimeError, match="PM_BACKUP_QUIESCE_MODE"):
        install_linux.build_plan(args)
    with pytest.raises(RuntimeError, match="PM_BACKUP_QUIESCE_MODE"):
        install_linux.apply_install(args)
    assert side_effects == []


def test_install_linux_enforces_online_quiesce_max_timeout_with_env_precedence(
    tmp_path,
    monkeypatch,
):
    from src.storage.sqlite.backup import ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS

    assert ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS == 270.0

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            "--enable-sqlite-backup-timer",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: true\n",
        encoding="utf-8",
    )

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    # 1. Online CLI timeout 271 rejected before any writes.
    over_cli = _make_args("--sqlite-backup-timeout", "271")
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.build_plan(over_cli)
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.apply_install(over_cli)
    assert side_effects == []

    # 2. Online env PM_BACKUP_TIMEOUT=271 overrides CLI 30 and is rejected before any writes.
    paths.env_file.write_text("PM_BACKUP_TIMEOUT=271\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.build_plan(_make_args())
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.apply_install(_make_args())
    assert side_effects == []

    # 3. Empty PM_BACKUP_TIMEOUT= in target env is rejected before any writes.
    paths.env_file.write_text("PM_BACKUP_TIMEOUT=\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="PM_BACKUP_TIMEOUT"):
        install_linux.build_plan(_make_args())
    with pytest.raises(RuntimeError, match="PM_BACKUP_TIMEOUT"):
        install_linux.apply_install(_make_args())
    assert side_effects == []

    # 4. Env overriding maintenance -> online triggers the 270s cap against CLI 271.
    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=online\n", encoding="utf-8")
    maint_cli_over = _make_args("--sqlite-backup-quiesce-mode", "maintenance", "--sqlite-backup-timeout", "271")
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.apply_install(maint_cli_over)
    assert side_effects == []

    # Positive cases: online 270, env override 60 over CLI 271, and maintenance > 270.
    monkeypatch.undo()
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": True, "verified": True, "checks": ["LoadCredentialEncrypted"]},
    )
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda calendar_specs, **kwargs: {
            "verified": True,
            "skipped": False,
            "checked_fields": sorted(calendar_specs),
        },
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    paths.env_file.unlink(missing_ok=True)
    ok_270 = install_linux.apply_install(_make_args("--sqlite-backup-timeout", "270"))
    assert ok_270["success"] is True
    assert ok_270["systemd"]["sqlite_backup"]["effective_timeout"] == 270

    paths.env_file.write_text("PM_BACKUP_TIMEOUT=60\n", encoding="utf-8")
    ok_env_override = install_linux.apply_install(_make_args("--sqlite-backup-timeout", "271"))
    assert ok_env_override["success"] is True
    assert ok_env_override["systemd"]["sqlite_backup"]["timeout"] == 271
    assert ok_env_override["systemd"]["sqlite_backup"]["effective_timeout"] == 60

    paths.env_file.unlink(missing_ok=True)
    ok_maint = install_linux.apply_install(
        _make_args("--sqlite-backup-quiesce-mode", "maintenance", "--sqlite-backup-timeout", "600")
    )
    assert ok_maint["success"] is True
    assert ok_maint["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert ok_maint["systemd"]["sqlite_backup"]["effective_timeout"] == 600

    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=maintenance\nPM_BACKUP_TIMEOUT=400\n", encoding="utf-8")
    ok_env_maint = install_linux.apply_install(_make_args())
    assert ok_env_maint["success"] is True
    assert ok_env_maint["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert ok_env_maint["systemd"]["sqlite_backup"]["effective_timeout"] == 400


@pytest.mark.parametrize(
    "bad_calendar",
    [
        "not-a-calendar",
        "every day",
        "2026-13-01 08:00:00",
        "*-*-* 25:00:00",
        "*-*-* 03:30:00 Invalid/Timezone_XYZ",
        "--help",
        "daily\nExecStart=/bin/evil",
    ],
)
def test_install_linux_rejects_invalid_on_calendar_expressions_before_any_writes(
    tmp_path,
    monkeypatch,
    bad_calendar,
):
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-sqlite-backup-timer",
        f"--sqlite-backup-on-calendar={bad_calendar}",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: true\n",
        encoding="utf-8",
    )

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.build_plan(args)
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.apply_install(args)
    assert side_effects == []


def test_install_linux_accepts_valid_custom_calendars_and_runs_systemd_analyze_probe(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    for valid_calendar in (
        "daily",
        "*-*-* 04:00:00",
        "Mon,Wed,Fri 09:30 Asia/Shanghai",
        "*-*-~01 00:00:00 UTC",
    ):
        args = _args(tmp_path, "--apply", "--sqlite-backup-on-calendar", valid_calendar)
        plan = install_linux.build_plan(args)
        assert plan["systemd"]["sqlite_backup"]["on_calendar"] == valid_calendar
        applied = install_linux.apply_install(args)
        assert applied["success"] is True

    # Real probe invokes systemd-analyze calendar when available and fails before writes if rejected.
    probe_calls: list[list[str]] = []

    def _ok_runner(command, **kwargs):
        probe_calls.append(list(command))
        return subprocess.CompletedProcess(command, 0, "", "")

    res = _REAL_SYSTEMD_CALENDAR_PROBE(
        {"sqlite_backup_on_calendar": "*-*-* 04:00:00"},
        which=lambda name: "/usr/bin/systemd-analyze" if name == "systemd-analyze" else None,
        runner=_ok_runner,
    )
    assert res["verified"] is True
    assert probe_calls == [["/usr/bin/systemd-analyze", "calendar", "*-*-* 04:00:00"]]

    def _reject_runner(command, **kwargs):
        return subprocess.CompletedProcess(command, 1, "", "Failed to parse calendar specification")

    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda specs: _REAL_SYSTEMD_CALENDAR_PROBE(
            specs,
            which=lambda name: "/usr/bin/systemd-analyze" if name == "systemd-analyze" else None,
            runner=_reject_runner,
        ),
    )
    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    with pytest.raises(ValueError, match="systemd-analyze calendar rejected"):
        install_linux.apply_install(_args(tmp_path, "--apply", "--sqlite-backup-on-calendar", "daily"))
    assert side_effects == []


def test_install_linux_preserves_existing_sqlite_backup_settings_on_reapply(
    tmp_path,
    monkeypatch,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    # First apply: enable SQLite backup timer with maintenance mode, weekly schedule, and 600s timeout.
    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True
    assert first["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert first["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert first["systemd"]["sqlite_backup"]["timeout"] == 600
    assert first["systemd"]["sqlite_backup"]["effective_timeout"] == 600
    assert first["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")
    assert "Environment=PM_BACKUP_TIMEOUT=600" in backup_service_path.read_text(encoding="utf-8")
    assert "OnCalendar=weekly" in backup_timer_path.read_text(encoding="utf-8")

    # Second apply: only enable quality timer (no --sqlite-backup-* flags).
    # Must preserve maintenance / 600 / weekly instead of resetting to online / 30 / daily.
    commands.clear()
    second_plan = install_linux.build_plan(_make_args("--enable-quality-timer"))
    assert second_plan["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert second_plan["systemd"]["sqlite_backup"]["timeout"] == 600
    assert second_plan["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"

    second = install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert second["success"] is True
    assert second["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert second["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert second["systemd"]["sqlite_backup"]["timeout"] == 600
    assert second["systemd"]["sqlite_backup"]["effective_timeout"] == 600
    assert second["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")
    assert "Environment=PM_BACKUP_TIMEOUT=600" in backup_service_path.read_text(encoding="utf-8")
    assert "OnCalendar=weekly" in backup_timer_path.read_text(encoding="utf-8")
    assert ["systemctl", "enable", "--now", install_linux.QUALITY_TIMER_NAME] in commands

    # Third apply: override only OnCalendar while keeping maintenance / 600 intact.
    third = install_linux.apply_install(_make_args("--sqlite-backup-on-calendar", "*-*-* 04:00:00"))
    assert third["success"] is True
    assert third["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert third["systemd"]["sqlite_backup"]["timeout"] == 600
    assert third["systemd"]["sqlite_backup"]["on_calendar"] == "*-*-* 04:00:00"
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")
    assert "Environment=PM_BACKUP_TIMEOUT=600" in backup_service_path.read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 04:00:00" in backup_timer_path.read_text(encoding="utf-8")

    # Explicit online mode without reducing inherited 600s timeout fails before any writes.
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.apply_install(_make_args("--sqlite-backup-quiesce-mode", "online"))
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")

    # Target env overriding PM_BACKUP_QUIESCE_MODE=online defeats preserved maintenance when enabling timer.
    paths.env_file.write_text("PM_BACKUP_QUIESCE_MODE=online\nPM_BACKUP_TIMEOUT=30\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="service.backup_quiesce.enabled is false"):
        install_linux.apply_install(_make_args("--enable-sqlite-backup-timer"))
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "bad_calendar",
    [
        "*-*-* ０３:３０:００",
        "*-*-* 03：30：00",
        "*-*-* 03:30:00/9999999999999999999999999999999999",
        "*-*-* 03:30:00/60",
        "*-*-* 03:00/60:00",
        "*-*-* 00/24:30:00",
        "*-*-01/32 03:30:00",
        "*-01/13-* 03:30:00",
        "2026/10000-*-* 03:30:00",
        "*-*-* 03:30:00/0",
        "*-*-* 03:30:00/１５",
        "*-*-~* 03:30:00",
        "*-*-* 20..10:00:00",
        "*-*-* 03:30:10.9..10.1",
        "*-*-* 03:30:10.9..10",
        "*-*-* 03:30:10.1..10.05",
        "*-*-* 03:30:10.000002..10.000001",
        "*-*-* 03:30:00\tUTC",
    ],
)
def test_install_linux_rejects_fullwidth_and_oversized_calendar_steps_without_systemd_analyze(
    tmp_path,
    monkeypatch,
    bad_calendar,
):
    # Use the real probe with systemd-analyze missing (which -> None) and zero credentials.
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda specs: _REAL_SYSTEMD_CALENDAR_PROBE(specs, which=lambda _name: None),
    )
    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-sqlite-backup-timer",
        f"--sqlite-backup-on-calendar={bad_calendar}",
    ])
    paths = install_linux.build_paths(args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: true\n",
        encoding="utf-8",
    )

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.build_plan(args)
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.apply_install(args)
    assert side_effects == []


def test_install_linux_rejects_fullwidth_interval_and_accepts_valid_bounded_steps_without_systemd_analyze(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda specs: _REAL_SYSTEMD_CALENDAR_PROBE(specs, which=lambda _name: None),
    )
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: None)

    args_bad_interval = _args(tmp_path, "--apply", "--quality-refresh-interval", "１５min")
    with pytest.raises(ValueError, match="quality_refresh_interval"):
        install_linux.apply_install(args_bad_interval)

    ok_args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(tmp_path / "etc"),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(tmp_path / "systemd"),
        "--launcher", str(tmp_path / "bin" / "pm"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
        "--apply",
        "--enable-sqlite-backup-timer",
        "--sqlite-backup-on-calendar", "*-*-* 04:00:00/59 Asia/Shanghai",
    ])
    paths = install_linux.build_paths(ok_args)
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n"
        "service:\n  backup_quiesce:\n    enabled: true\n",
        encoding="utf-8",
    )
    applied = install_linux.apply_install(ok_args)
    assert applied["success"] is True
    assert applied["systemd"]["sqlite_backup"]["on_calendar"] == "*-*-* 04:00:00/59 Asia/Shanghai"

    for valid_frac_calendar in (
        "*-*-* 03:30:10.1..10.9",
        "*-*-* 03:30:10..10.1",
        "*-*-* 03:30:10.05..10.1",
        "*-*-* 03:30:10.0..10",
        "*-*-* 03:30:10..10.0",
    ):
        frac_args = install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-on-calendar", valid_frac_calendar,
        ])
        frac_res = install_linux.apply_install(frac_args)
        assert frac_res["success"] is True
        assert frac_res["systemd"]["sqlite_backup"]["on_calendar"] == valid_frac_calendar


def test_install_linux_fails_closed_when_existing_sqlite_backup_unit_unreadable_or_corrupt(
    tmp_path,
    monkeypatch,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    # First-install control: missing unit files (FileNotFoundError) fall back to defaults.
    initial_plan = install_linux.build_plan(_make_args())
    assert initial_plan["systemd"]["sqlite_backup"]["quiesce_mode"] == "online"
    assert initial_plan["systemd"]["sqlite_backup"]["timeout"] == install_linux.DEFAULT_SQLITE_BACKUP_TIMEOUT
    assert initial_plan["systemd"]["sqlite_backup"]["on_calendar"] == install_linux.DEFAULT_SQLITE_BACKUP_ON_CALENDAR

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    original_service_text = backup_service_path.read_text(encoding="utf-8")
    original_timer_text = backup_timer_path.read_text(encoding="utf-8")
    real_read_text = Path.read_text

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    # 1. Existing backup service raises non-FileNotFoundError OSError -> fail closed, zero side effects.
    def _fail_service_read(self: Path, *args, **kwargs):
        if self == backup_service_path:
            raise OSError(5, "Input/output error")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fail_service_read)
    with pytest.raises(RuntimeError, match="failed to read existing SQLite backup service unit"):
        install_linux.build_plan(_make_args("--enable-quality-timer"))
    with pytest.raises(RuntimeError, match="failed to read existing SQLite backup service unit"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    # 2. Existing backup timer raises PermissionError -> fail closed, zero side effects.
    def _fail_timer_read(self: Path, *args, **kwargs):
        if self == backup_timer_path:
            raise PermissionError(13, "Permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _fail_timer_read)
    with pytest.raises(RuntimeError, match="failed to read existing SQLite backup timer unit"):
        install_linux.build_plan(_make_args("--enable-quality-timer"))
    with pytest.raises(RuntimeError, match="failed to read existing SQLite backup timer unit"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    # 3. Corrupted / unparseable existing service or timer units -> fail closed, zero side effects.
    monkeypatch.setattr(Path, "read_text", real_read_text)
    backup_service_path.write_bytes(b"\xff\xfeinvalid-utf8")
    with pytest.raises(RuntimeError, match="failed to read existing SQLite backup service unit"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    backup_service_path.write_text("[Service]\nEnvironment=PM_BACKUP_QUIESCE_MODE=maintenance\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="failed to parse existing SQLite backup service unit"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    backup_service_path.write_text(
        "[Service]\nEnvironment=PM_BACKUP_QUIESCE_MODE=bogus\nEnvironment=PM_BACKUP_TIMEOUT=600\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="invalid PM_BACKUP_QUIESCE_MODE"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    backup_service_path.write_text(original_service_text, encoding="utf-8")
    backup_timer_path.write_text("[Timer]\nPersistent=true\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="failed to parse existing SQLite backup timer unit"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []

    backup_timer_path.write_text(original_timer_text, encoding="utf-8")
    assert backup_service_path.read_text(encoding="utf-8") == original_service_text
    assert backup_timer_path.read_text(encoding="utf-8") == original_timer_text


@pytest.mark.parametrize("fail_second_read_target", ["service", "timer"])
def test_install_linux_apply_reads_existing_sqlite_backup_units_once_before_writes(
    tmp_path,
    monkeypatch,
    fail_second_read_target,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    target_path = backup_service_path if fail_second_read_target == "service" else backup_timer_path

    real_read_text = Path.read_text
    real_mkdirs = install_linux._mkdirs
    real_write_text = install_linux._write_text

    read_counts: dict[Path, int] = {backup_service_path: 0, backup_timer_path: 0}
    events: list[str] = []
    run_commands: list[list[str]] = []

    def _counting_read_text(self: Path, *args, **kwargs):
        if self in read_counts:
            read_counts[self] += 1
            events.append("read_service" if self == backup_service_path else "read_timer")
            if self == target_path and read_counts[self] >= 2:
                raise OSError(5, "Input/output error")
        return real_read_text(self, *args, **kwargs)

    def _tracked_mkdirs(dirs):
        events.append("mkdirs")
        return real_mkdirs(dirs)

    def _tracked_write_text(path, content, **kwargs):
        events.append("write")
        return real_write_text(path, content, **kwargs)

    def _tracked_run(command, **kwargs):
        events.append("run")
        run_commands.append(list(command))

    monkeypatch.setattr(Path, "read_text", _counting_read_text)
    monkeypatch.setattr(install_linux, "_mkdirs", _tracked_mkdirs)
    monkeypatch.setattr(install_linux, "_write_text", _tracked_write_text)
    monkeypatch.setattr(install_linux.subprocess, "run", _tracked_run)

    result = install_linux.apply_install(_make_args("--enable-quality-timer"))

    assert result["success"] is True
    assert result["dry_run"] is False
    assert result["systemd"]["enable_quality_timer"] is True
    assert result["systemd"]["feishu_credentials"]["preflight_run"] is True
    assert result["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert result["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert result["systemd"]["sqlite_backup"]["timeout"] == 600
    assert result["systemd"]["sqlite_backup"]["effective_timeout"] == 600
    assert result["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"
    assert result["writes"][str(backup_service_path)] == "written"
    assert result["writes"][str(backup_timer_path)] == "written"
    assert run_commands == [
        ["systemctl", "daemon-reload"],
        ["systemctl", "start", install_linux.FEISHU_PREFLIGHT_SERVICE_NAME],
        ["systemctl", "enable", "--now", install_linux.QUALITY_TIMER_NAME],
    ]
    assert read_counts[backup_service_path] == 1
    assert read_counts[backup_timer_path] == 1
    first_mutation_idx = next(i for i, ev in enumerate(events) if ev in {"mkdirs", "write", "run"})
    assert all(ev not in {"read_service", "read_timer"} for ev in events[first_mutation_idx:])

    monkeypatch.setattr(Path, "read_text", real_read_text)
    rendered_service = backup_service_path.read_text(encoding="utf-8")
    rendered_timer = backup_timer_path.read_text(encoding="utf-8")
    assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in rendered_service
    assert "Environment=PM_BACKUP_TIMEOUT=600" in rendered_service
    assert "OnCalendar=weekly" in rendered_timer


def test_install_linux_fails_closed_on_multiple_existing_sqlite_backup_unit_settings(
    tmp_path,
    monkeypatch,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    original_service_text = backup_service_path.read_text(encoding="utf-8")
    original_timer_text = backup_timer_path.read_text(encoding="utf-8")

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    # 1. Multiple OnCalendar= lines in existing backup timer (reversed range + weekly, daily + weekly, reset + weekly).
    for multi_timer in (
        "[Timer]\nOnCalendar=*-*-* 03:30:10.9..10.1\nOnCalendar=weekly\nPersistent=true\n",
        "[Timer]\nOnCalendar=daily\nOnCalendar=weekly\nPersistent=true\n",
        "[Timer]\nOnCalendar=\nOnCalendar=weekly\nPersistent=true\n",
    ):
        backup_service_path.write_text(original_service_text, encoding="utf-8")
        backup_timer_path.write_text(multi_timer, encoding="utf-8")
        with pytest.raises(RuntimeError, match="multiple OnCalendar entries"):
            install_linux.build_plan(_make_args("--enable-quality-timer"))
        with pytest.raises(RuntimeError, match="multiple OnCalendar entries"):
            install_linux.apply_install(_make_args("--enable-quality-timer"))
        assert side_effects == []
        assert backup_timer_path.read_text(encoding="utf-8") == multi_timer

    # 2. Multiple PM_BACKUP_QUIESCE_MODE entries in existing backup service.
    multi_mode_service = (
        "[Service]\n"
        "Environment=PM_BACKUP_QUIESCE_MODE=online\n"
        "Environment=PM_BACKUP_QUIESCE_MODE=maintenance\n"
        "Environment=PM_BACKUP_TIMEOUT=600\n"
    )
    backup_timer_path.write_text(original_timer_text, encoding="utf-8")
    backup_service_path.write_text(multi_mode_service, encoding="utf-8")
    with pytest.raises(RuntimeError, match="multiple PM_BACKUP_QUIESCE_MODE entries"):
        install_linux.build_plan(_make_args("--enable-quality-timer"))
    with pytest.raises(RuntimeError, match="multiple PM_BACKUP_QUIESCE_MODE entries"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []
    assert backup_service_path.read_text(encoding="utf-8") == multi_mode_service

    # 3. Multiple PM_BACKUP_TIMEOUT entries in existing backup service.
    multi_timeout_service = (
        "[Service]\n"
        "Environment=PM_BACKUP_QUIESCE_MODE=maintenance\n"
        "Environment=PM_BACKUP_TIMEOUT=600\n"
        "Environment=PM_BACKUP_TIMEOUT=30\n"
    )
    backup_service_path.write_text(multi_timeout_service, encoding="utf-8")
    with pytest.raises(RuntimeError, match="multiple PM_BACKUP_TIMEOUT entries"):
        install_linux.build_plan(_make_args("--enable-quality-timer"))
    with pytest.raises(RuntimeError, match="multiple PM_BACKUP_TIMEOUT entries"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []
    assert backup_service_path.read_text(encoding="utf-8") == multi_timeout_service

    # 4. Single invalid reversed fractional OnCalendar= still fails closed before writes.
    backup_service_path.write_text(original_service_text, encoding="utf-8")
    bad_single_timer = "[Timer]\nOnCalendar=*-*-* 03:30:10.9..10.1\nPersistent=true\n"
    backup_timer_path.write_text(bad_single_timer, encoding="utf-8")
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.build_plan(_make_args("--enable-quality-timer"))
    with pytest.raises(ValueError, match="sqlite_backup_on_calendar"):
        install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert side_effects == []
    assert backup_timer_path.read_text(encoding="utf-8") == bad_single_timer


def test_install_linux_fails_closed_on_systemd_env_and_calendar_edge_syntax(
    tmp_path,
    monkeypatch,
    capsys,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _base_argv(*extra: str) -> list[str]:
        return [
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ]

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args(_base_argv(*extra))

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    original_service_text = backup_service_path.read_text(encoding="utf-8")
    original_timer_text = backup_timer_path.read_text(encoding="utf-8")

    side_effects: list[object] = []
    monkeypatch.setattr(install_linux, "_mkdirs", lambda ps: side_effects.append(("mkdirs", ps)))
    monkeypatch.setattr(
        install_linux,
        "_prepare_runtime_ownership",
        lambda *a, **k: side_effects.append("chown"),
    )
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kwargs: side_effects.append(("write", str(path))),
    )
    monkeypatch.setattr(
        install_linux.subprocess,
        "run",
        lambda command, **kwargs: side_effects.append(("run", command)),
    )

    # 1. Service Environment= duplicates and lossy syntax fail closed before writes or systemctl.
    service_rejection_cases = [
        (
            original_service_text + "Environment='PM_BACKUP_TIMEOUT=30'\n",
            "multiple PM_BACKUP_TIMEOUT entries",
        ),
        (
            original_service_text + "Environment=TZ=UTC PM_BACKUP_QUIESCE_MODE=online\n",
            "multiple PM_BACKUP_QUIESCE_MODE entries",
        ),
        (
            original_service_text + "Environment='PM_BACKUP_QUIESCE_MODE=online'\n",
            "multiple PM_BACKUP_QUIESCE_MODE entries",
        ),
        (
            original_service_text + "Environment=TZ=UTC PM_BACKUP_TIMEOUT=30\n",
            "multiple PM_BACKUP_TIMEOUT entries",
        ),
        (
            original_service_text + "Environment=\"TZ=UTC\" 'PM_BACKUP_TIMEOUT=30'\n",
            "multiple PM_BACKUP_TIMEOUT entries",
        ),
        (
            original_service_text + "Environment='TZ=UTC' \"PM_BACKUP_QUIESCE_MODE=online\"\n",
            "multiple PM_BACKUP_QUIESCE_MODE entries",
        ),
        (
            "[Service]\n"
            "Environment=PM_BACKUP_QUIESCE_MODE=maintenance\n"
            "Environment=PM_BACKUP_TIMEOUT=600 PM_BACKUP_TIMEOUT=30\n",
            "multiple PM_BACKUP_TIMEOUT entries",
        ),
        (
            "[Service]\n"
            "Environment=PM_BACKUP_QUIESCE_MODE=maintenance PM_BACKUP_QUIESCE_MODE=online\n"
            "Environment=PM_BACKUP_TIMEOUT=600\n",
            "multiple PM_BACKUP_QUIESCE_MODE entries",
        ),
        (
            original_service_text + 'Environment="PM_BACKUP_TIMEOUT=30\n',
            "unclosed quote",
        ),
        (
            original_service_text + "Environment='PM_BACKUP_TIMEOUT=30\n",
            "unclosed quote",
        ),
        (
            original_service_text + 'Environment=TZ=UTC "PM_BACKUP_QUIESCE_MODE=online\n',
            "unclosed quote",
        ),
        (
            original_service_text + "Environment=\n",
            "empty Environment= reset",
        ),
        (
            "[Service]\n"
            "Environment=\n"
            "Environment=PM_BACKUP_QUIESCE_MODE=maintenance\n"
            "Environment=PM_BACKUP_TIMEOUT=600\n",
            "empty Environment= reset",
        ),
        (
            original_service_text + r"Environment=\x50M_BACKUP_TIMEOUT=30" + "\n",
            "unsupported escape sequence",
        ),
        (
            original_service_text + r"Environment='PM_BACKUP_TIMEOUT=30\'" + "\n",
            "unsupported escape sequence inside single quotes",
        ),
        (
            original_service_text + "Environment=PM_BACKUP_TIMEOUT\n",
            "malformed assignment without '='",
        ),
        (
            original_service_text + "Environment=TZ=UTC \\\n  PM_BACKUP_TIMEOUT=30\n",
            "unsupported line continuation in Environment=",
        ),
        (
            "[Service]\n"
            "Environment=PM_BACKUP_QUIESCE_MODE=maintenance \\\n"
            "  PM_BACKUP_TIMEOUT=600\n",
            "unsupported line continuation in Environment=",
        ),
        (
            "[Service]\n"
            "Environment=PM_BACKUP_QUIESCE_MODE=maintenance\n"
            "Environment=PM_BACKUP_TIMEOUT=600 \\\n",
            "unsupported line continuation in Environment=",
        ),
        (
            original_service_text + "Environment=LANG=C \\\n  PM_BACKUP_QUIESCE_MODE=online\n",
            "unsupported line continuation in Environment=",
        ),
        (
            original_service_text + 'Environment=LANG=C \\\n  "LC_ALL=C\n',
            "unclosed quote",
        ),
        (
            original_service_text + "Environment=LANG=C \\\n  LC_ALL\n",
            "malformed assignment without '='",
        ),
        (
            original_service_text + "Environment=LANG=C \\\n  " + r"\x4cC_ALL=C" + "\n",
            "unsupported escape sequence",
        ),
        (
            original_service_text + "Environment=LANG=C \\\n",
            "unsupported line continuation in Environment=",
        ),
        (
            original_service_text + "Environment=LANG=C \\",
            "unsupported line continuation in Environment=",
        ),
        (
            original_service_text + "Environment=LANG=C \\\n# trailing comment\n",
            "unsupported line continuation in Environment=",
        ),
    ]

    backup_timer_path.write_text(original_timer_text, encoding="utf-8")
    for mutated_service, expected_error in service_rejection_cases:
        backup_service_path.write_text(mutated_service, encoding="utf-8")
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.build_plan(_make_args("--enable-quality-timer"))
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.apply_install(_make_args("--enable-quality-timer"))
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.main(_base_argv("--enable-quality-timer", "--json"))
        assert capsys.readouterr().out == ""
        assert side_effects == []
        assert backup_service_path.read_text(encoding="utf-8") == mutated_service

    # 2. Timer OnCalendar= edge cases (empty reset, line continuations, swallowed OnCalendar=).
    timer_rejection_cases = [
        (
            "[Timer]\nOnCalendar=\nPersistent=true\n",
            "unsupported empty OnCalendar= reset",
        ),
        (
            "[Timer]\nOnCalendar=*-*-* \\\n  03:30:00 Asia/Shanghai\nPersistent=true\n",
            "unsupported line continuation in OnCalendar=",
        ),
        (
            "[Timer]\nOnCalendar=weekly \\\n",
            "unsupported line continuation in OnCalendar=",
        ),
        (
            "[Timer]\nPersistent=true \\\nOnCalendar=weekly\n",
            "missing required \\[Timer\\] OnCalendar",
        ),
    ]

    backup_service_path.write_text(original_service_text, encoding="utf-8")
    for mutated_timer, expected_error in timer_rejection_cases:
        backup_timer_path.write_text(mutated_timer, encoding="utf-8")
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.build_plan(_make_args("--enable-quality-timer"))
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.apply_install(_make_args("--enable-quality-timer"))
        with pytest.raises(RuntimeError, match=expected_error):
            install_linux.main(_base_argv("--enable-quality-timer", "--json"))
        assert capsys.readouterr().out == ""
        assert side_effects == []
        assert backup_timer_path.read_text(encoding="utf-8") == mutated_timer


def test_install_linux_preserves_valid_quoted_and_unrelated_sqlite_backup_env_lines(
    tmp_path,
    monkeypatch,
    capsys,
):
    import json

    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _base_argv(*extra: str) -> list[str]:
        return [
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ]

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args(_base_argv(*extra))

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", "600",
        )
    )
    assert first["success"] is True

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    backup_timer_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_TIMER_NAME
    original_service_text = backup_service_path.read_text(encoding="utf-8")
    original_timer_text = backup_timer_path.read_text(encoding="utf-8")

    valid_service_variants = [
        (
            "[Service]\n"
            'Environment="PM_BACKUP_QUIESCE_MODE=maintenance"\n'
            'Environment="PM_BACKUP_TIMEOUT=600"\n'
            'Environment="PM_NOTE=see PM_BACKUP_TIMEOUT=30 and PM_BACKUP_QUIESCE_MODE=online"\n'
        ),
        (
            "[Service]\n"
            "Environment='PM_BACKUP_QUIESCE_MODE=maintenance'\n"
            "Environment='PM_BACKUP_TIMEOUT=600'\n"
            "Environment='PM_NOTE=PM_BACKUP_TIMEOUT=30'\n"
        ),
        (
            "[Service]\n"
            "Environment=TZ=UTC PM_BACKUP_QUIESCE_MODE=maintenance PM_BACKUP_TIMEOUT=600\n"
            "ExecStart=/usr/bin/flock -n /run/lock \\\n"
            "  /opt/portfolio-management/current/scripts/portfolio_scheduled_job.sh sqlite-backup\n"
        ),
        (
            original_service_text
            + "Environment=LANG=C \\\n"
            + "  LC_ALL=C\n"
        ),
        (
            original_service_text
            + "Environment=LANG=C \\\n"
            + "# comment inside unrelated continuation\n"
            + "  LC_ALL=C\n"
            + "ReadWritePaths=/var/lib/pm \\\n"
            + "  /tmp\n"
        ),
        (
            original_service_text
            + "Environment=LANG=C \\\n"
            + '  "PM_NOTE=see PM_BACKUP_TIMEOUT=30 and PM_BACKUP_QUIESCE_MODE=online"\n'
        ),
    ]

    for service_text in valid_service_variants:
        backup_service_path.write_text(service_text, encoding="utf-8")
        backup_timer_path.write_text(original_timer_text, encoding="utf-8")
        plan = install_linux.build_plan(_make_args("--enable-quality-timer"))
        assert plan["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
        assert plan["systemd"]["sqlite_backup"]["timeout"] == 600
        assert plan["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"

        commands.clear()
        rc = install_linux.main(_base_argv("--enable-quality-timer", "--json"))
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["success"] is True
        assert payload["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
        assert payload["systemd"]["sqlite_backup"]["timeout"] == 600
        assert payload["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"
        assert "Environment=PM_BACKUP_QUIESCE_MODE=maintenance" in backup_service_path.read_text(encoding="utf-8")
        assert "Environment=PM_BACKUP_TIMEOUT=600" in backup_service_path.read_text(encoding="utf-8")
        assert "OnCalendar=weekly" in backup_timer_path.read_text(encoding="utf-8")
        assert ["systemctl", "enable", "--now", install_linux.QUALITY_TIMER_NAME] in commands


@pytest.mark.parametrize("large_timeout", [999999999, 1000000000, 10000000000000000001])
def test_install_linux_preserves_large_maintenance_sqlite_backup_timeout_on_reapply(
    tmp_path,
    monkeypatch,
    large_timeout,
):
    commands: list[list[str]] = []
    monkeypatch.setattr(install_linux.subprocess, "run", lambda command, check: commands.append(command))

    def _make_args(*extra: str):
        return install_linux.build_parser().parse_args([
            "--app-dir", str(tmp_path / "app"),
            "--config-dir", str(tmp_path / "etc"),
            "--data-dir", str(tmp_path / "state"),
            "--reports-dir", str(tmp_path / "reports"),
            "--systemd-dir", str(tmp_path / "systemd"),
            "--launcher", str(tmp_path / "bin" / "pm"),
            "--run-user", "portfolio",
            "--options-monitor-env-file", str(tmp_path / "options-monitor.env"),
            "--apply",
            *extra,
        ])

    paths = install_linux.build_paths(_make_args())
    paths.config_file.parent.mkdir(parents=True, exist_ok=True)
    paths.config_file.write_text(
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "service:\n"
        "  backup_quiesce:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )

    first = install_linux.apply_install(
        _make_args(
            "--enable-sqlite-backup-timer",
            "--sqlite-backup-quiesce-mode", "maintenance",
            "--sqlite-backup-on-calendar", "weekly",
            "--sqlite-backup-timeout", str(large_timeout),
        )
    )
    assert first["success"] is True
    assert first["systemd"]["sqlite_backup"]["timeout"] == large_timeout
    assert first["systemd"]["sqlite_backup"]["effective_timeout"] == large_timeout

    reapply_plan = install_linux.build_plan(_make_args("--enable-quality-timer"))
    assert reapply_plan["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert reapply_plan["systemd"]["sqlite_backup"]["timeout"] == large_timeout
    assert reapply_plan["systemd"]["sqlite_backup"]["effective_timeout"] == large_timeout
    assert reapply_plan["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"

    second = install_linux.apply_install(_make_args("--enable-quality-timer"))
    assert second["success"] is True
    assert second["systemd"]["sqlite_backup"]["quiesce_mode"] == "maintenance"
    assert second["systemd"]["sqlite_backup"]["effective_quiesce_mode"] == "maintenance"
    assert second["systemd"]["sqlite_backup"]["timeout"] == large_timeout
    assert second["systemd"]["sqlite_backup"]["effective_timeout"] == large_timeout
    assert second["systemd"]["sqlite_backup"]["on_calendar"] == "weekly"

    backup_service_path = paths.systemd_dir / install_linux.SQLITE_BACKUP_SERVICE_NAME
    assert f"Environment=PM_BACKUP_TIMEOUT={large_timeout}" in backup_service_path.read_text(encoding="utf-8")

    # Switching to online without reducing the inherited large timeout fails closed before writes.
    with pytest.raises(ValueError, match="ONLINE_QUIESCE_TIMEOUT_EXCEEDED"):
        install_linux.apply_install(_make_args("--sqlite-backup-quiesce-mode", "online"))
    assert f"Environment=PM_BACKUP_TIMEOUT={large_timeout}" in backup_service_path.read_text(encoding="utf-8")


def test_install_linux_standalone_import_without_pydantic_and_deploy_doc_uses_venv(tmp_path):
    import json
    import re
    import sys

    from src import config as app_config
    from src.storage.sqlite.backup import ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS

    # 1. Installer local helpers/constants stay in exact sync with src.config and sqlite backup.
    assert install_linux.ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS == ONLINE_QUIESCE_MAX_TIMEOUT_SECONDS
    for raw in ("feishu", "SQLITE", " sqlite "):
        assert install_linux.normalize_storage_backend(raw) == app_config.normalize_storage_backend(raw)
    for bad in (None, True, "", "postgres"):
        with pytest.raises(ValueError):
            install_linux.normalize_storage_backend(bad)
        with pytest.raises(ValueError):
            app_config.normalize_storage_backend(bad)
    for raw in (True, False, 1, 0, "true", "false", "YES", "off", "1", "0"):
        assert install_linux.parse_strict_bool(raw) is app_config.parse_strict_bool(raw)
    for bad in (None, 2, "maybe", ""):
        with pytest.raises(ValueError):
            install_linux.parse_strict_bool(bad)
        with pytest.raises(ValueError):
            app_config.parse_strict_bool(bad)

    # 2. Executing scripts/install_linux.py --json succeeds with only stdlib + PyYAML (all site-packages stripped).
    repo_root = Path(__file__).resolve().parents[1]
    script_path = repo_root / "scripts" / "install_linux.py"
    harness = (
        "import runpy, sys, yaml\n"
        "assert yaml is not None\n"
        "sys.path = [p for p in sys.path if 'site-packages' not in p and 'dist-packages' not in p]\n"
        "sys.argv = [sys.argv[1], '--json', '--app-dir', sys.argv[2], '--config-dir', sys.argv[3], "
        "'--data-dir', sys.argv[4], '--reports-dir', sys.argv[5], '--systemd-dir', sys.argv[6], "
        "'--launcher', sys.argv[7], '--options-monitor-env-file', sys.argv[8]]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            harness,
            str(script_path),
            str(tmp_path / "app"),
            str(tmp_path / "etc"),
            str(tmp_path / "state"),
            str(tmp_path / "reports"),
            str(tmp_path / "systemd"),
            str(tmp_path / "bin" / "pm"),
            str(tmp_path / "options-monitor.env"),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["success"] is True
    assert payload["dry_run"] is True

    # 3. docs/deploy-linux.md invokes scripts/install_linux.py through ./.venv/bin/python (never bare system python3).
    deploy_doc = (repo_root / "docs" / "deploy-linux.md").read_text(encoding="utf-8")
    assert "python3 scripts/install_linux.py" not in deploy_doc
    assert "`scripts/install_linux.py --apply" not in deploy_doc
    venv_invocations = re.findall(
        r"(?:sudo\s+)?\./\.venv/bin/python\s+scripts/install_linux\.py\s+[^\n`]+",
        deploy_doc,
    )
    assert any("--json" in cmd for cmd in venv_invocations)
    assert any("--apply" in cmd and "--enable-lynx-api" in cmd for cmd in venv_invocations)
    assert any("--apply" in cmd and "--enable-sqlite-backup-timer" in cmd for cmd in venv_invocations)
