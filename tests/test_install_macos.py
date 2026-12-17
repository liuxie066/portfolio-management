from __future__ import annotations

import json
import plistlib
import sys
from pathlib import Path

import pytest

from scripts import install_macos


def _fixture_paths(tmp_path: Path, monkeypatch) -> tuple[object, dict[str, Path]]:
    if sys.platform != "darwin":
        monkeypatch.setattr(install_macos.sys, "platform", "darwin")
        monkeypatch.setattr(install_macos, "PLUTIL", "/usr/bin/true")
    app = tmp_path / "current"
    (app / ".venv/bin").mkdir(parents=True)
    (app / "scripts").mkdir()
    for name in (
        "pm", "scripts/pm.py", "scripts/serve.py",
        "scripts/portfolio_scheduled_job.sh", "scripts/macos_preflight.sh",
        ".venv/bin/python", ".venv/pyvenv.cfg",
    ):
        path = app / name
        path.write_text("placeholder\n")
        path.chmod(0o700)
    config = tmp_path / "config.yaml"
    config.write_text("feishu:\n  agent:\n    app_id: cli_test\n")
    config.chmod(0o600)
    keychain = tmp_path / "login.keychain-db"
    keychain.write_bytes(b"test")
    keychain.chmod(0o600)
    for name in ("data", "reports", "logs", "LaunchAgents"):
        path = tmp_path / name
        path.mkdir()
        path.chmod(0o700)
    paths = {
        "app": app, "config": config, "keychain": keychain,
        "data": tmp_path / "data", "reports": tmp_path / "reports",
        "logs": tmp_path / "logs", "agents": tmp_path / "LaunchAgents",
    }
    args = install_macos.build_parser().parse_args([
        "--plan", "--app-dir", str(app), "--config-file", str(config),
        "--data-dir", str(paths["data"]), "--reports-dir", str(paths["reports"]),
        "--log-dir", str(paths["logs"]),
        "--launch-agents-dir", str(paths["agents"]),
        "--keychain-file", str(keychain),
    ])
    return args, paths


def test_macos_plan_covers_all_jobs_without_loading_or_secrets(tmp_path, monkeypatch):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    _, rendered = install_macos.build_plan(args)
    assert set(rendered) == {
        "api", "events", "nav-morning", "futu-evening", "cash-flow-scan",
        "receipt-dispatch", "quality-refresh", "sqlite-backup", "preflight",
        "quality-preflight", "futu-preflight",
    }
    assert list(paths["agents"].iterdir()) == []

    jobs = {name: plistlib.loads(blob) for name, blob in rendered.items()}
    for name, job in jobs.items():
        env = job["EnvironmentVariables"]
        assert job["Label"] == f"{install_macos.LABEL_PREFIX}.{name}"
        assert job["Umask"] == 0o077
        assert env["PM_CREDENTIAL_BACKEND"] == "keychain"
        assert env["PM_KEYCHAIN_FILE"] == str(paths["keychain"])
        assert env["PM_REQUIRE_VENV"] == "1"
        assert "CREDENTIALS_DIRECTORY" not in env
        assert "PM_QUALITY_READ_TOKEN" not in env
        assert all("APP_SECRET" not in key for key in env)
        if name in {"api", "events"}:
            assert job["RunAtLoad"] is True
        else:
            assert "RunAtLoad" not in job
    assert jobs["api"]["ProgramArguments"][0] == str(paths["app"] / ".venv/bin/python")
    assert jobs["events"]["ProgramArguments"][1:3] == ["events", "listen"]
    assert jobs["nav-morning"]["EnvironmentVariables"]["PORTFOLIO_PM_BIN"] == str(paths["app"] / "pm")
    assert jobs["nav-morning"]["ProgramArguments"][-1] == "morning"
    assert jobs["futu-evening"]["ProgramArguments"][-1] == "evening"
    assert jobs["nav-morning"]["ProgramArguments"][4] == jobs["futu-evening"]["ProgramArguments"][4]
    assert len(jobs["nav-morning"]["StartCalendarInterval"]) == 6
    assert len(jobs["futu-evening"]["StartCalendarInterval"]) == 5
    assert [item["Minute"] for item in jobs["cash-flow-scan"]["StartCalendarInterval"]] == [0, 15, 30, 45]
    assert jobs["receipt-dispatch"]["StartInterval"] == 300
    assert jobs["quality-refresh"]["StartInterval"] == 900
    assert jobs["sqlite-backup"]["ProgramArguments"][-1] == "sqlite-backup"
    assert jobs["sqlite-backup"]["ProgramArguments"][0] == "/usr/bin/lockf"
    assert jobs["sqlite-backup"]["ProgramArguments"][4] == str(paths["data"] / "sqlite-backup.lock")
    assert jobs["sqlite-backup"]["EnvironmentVariables"]["PORTFOLIO_PM_BIN"] == str(paths["app"] / "pm")
    assert jobs["sqlite-backup"]["EnvironmentVariables"]["PM_BACKUP_QUIESCE_MODE"] == "online"
    assert jobs["sqlite-backup"]["EnvironmentVariables"]["PM_BACKUP_TIMEOUT"] == "30"
    assert jobs["sqlite-backup"]["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert jobs["quality-preflight"]["ProgramArguments"][1:3] == ["config", "quality-preflight"]
    assert jobs["futu-preflight"]["ProgramArguments"][1:3] == ["config", "futu-preflight"]


def test_macos_apply_writes_private_plists_only_and_is_idempotent(tmp_path, monkeypatch):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    prepared, rendered = install_macos.build_plan(args)
    first = install_macos.apply_install(prepared, rendered)
    assert set(first.values()) == {"written"}
    second = install_macos.apply_install(prepared, rendered)
    assert set(second.values()) == {"unchanged"}
    assert len(list(paths["agents"].glob("*.plist"))) == 11
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in paths["agents"].glob("*.plist"))


def test_macos_plan_rejects_plaintext_config_and_missing_venv(tmp_path, monkeypatch):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    paths["config"].write_text("feishu:\n  agent:\n    app_secret: forbidden\n")
    with pytest.raises(install_macos.InstallError, match="without plaintext secrets"):
        install_macos.build_plan(args)
    paths["config"].write_text("{}\n")
    (paths["app"] / ".venv/bin/python").unlink()
    with pytest.raises(install_macos.InstallError, match="required path is unavailable"):
        install_macos.build_plan(args)


def test_macos_plan_rejects_flat_plaintext_alias(tmp_path, monkeypatch):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    paths["config"].write_text("feishu.agent.app_secret: forbidden\n")
    with pytest.raises(install_macos.InstallError, match="without plaintext secrets"):
        install_macos.build_plan(args)


def test_macos_plan_accepts_owned_venv_python_symlink(tmp_path, monkeypatch):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    venv_python = paths["app"] / ".venv/bin/python"
    venv_python.unlink()
    venv_python.symlink_to(sys.executable)
    _, rendered = install_macos.build_plan(args)
    assert "api" in rendered


def test_macos_plan_json_contains_no_secret_bytes(tmp_path, monkeypatch, capsys):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    result = install_macos.main([
        "--plan", "--app-dir", str(paths["app"]),
        "--config-file", str(paths["config"]), "--data-dir", str(paths["data"]),
        "--reports-dir", str(paths["reports"]), "--log-dir", str(paths["logs"]),
        "--launch-agents-dir", str(paths["agents"]),
        "--keychain-file", str(paths["keychain"]),
    ])
    plan = json.loads(capsys.readouterr().out)
    assert result == 0
    assert plan["loaded"] is False
    assert len(plan["jobs"]) == 11
    assert "secret" not in json.dumps(plan).lower()


@pytest.mark.parametrize(
    "lynx_yaml",
    [
        "service:\n  lynx_api:\n    enabled: true\n    token: plaintext-lynx-secret\n",
        "service:\n  lynx_api:\n    enabled: false\n    token: plaintext-disabled-secret\n",
        "service:\n  lynx_api:\n    enabled: false\n    secondary_token: plaintext-secondary\n",
        "service:\n  lynx_api:\n    enabled: false\n    read_token: plaintext-read\n",
        "service:\n  lynx_api:\n    enabled: false\n    read_secondary_token: plaintext-read-sec\n",
        "service:\n  lynx_api:\n    enabled: false\n    tokens:\n      - plaintext-list-secret\n",
    ],
)
def test_macos_plan_rejects_plaintext_lynx_token_in_config(tmp_path, monkeypatch, lynx_yaml):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    paths["config"].write_text(lynx_yaml, encoding="utf-8")
    with pytest.raises(install_macos.InstallError, match="without plaintext secrets"):
        install_macos.build_plan(args)


@pytest.mark.parametrize(
    "lynx_yaml,expected_key",
    [
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    token: ''\n",
            "service.lynx_api.token",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: false\n    token: ''\n",
            "service.lynx_api.token",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    secondary_token: '   '\n",
            "service.lynx_api.secondary_token",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    read_token: null\n",
            "service.lynx_api.read_token",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: false\n    read_secondary_token: ''\n",
            "service.lynx_api.read_secondary_token",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    tokens: []\n",
            "service.lynx_api.tokens",
        ),
        (
            "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: false\n    read_tokens: []\n",
            "service.lynx_api.read_tokens",
        ),
        (
            "storage:\n  backend: sqlite\nservice.lynx_api.token: ''\n",
            "service.lynx_api.token",
        ),
    ],
)
def test_macos_plan_rejects_empty_and_null_lynx_token_keys(
    tmp_path,
    monkeypatch,
    lynx_yaml,
    expected_key,
):
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    paths["config"].write_text(lynx_yaml, encoding="utf-8")
    with pytest.raises(install_macos.InstallError, match="without plaintext secrets") as exc:
        install_macos.build_plan(args)
    assert expected_key in str(exc.value)
    assert "Keychain" in str(exc.value)


def test_macos_lynx_token_policy_aligns_with_runtime_keychain_resolution(tmp_path, monkeypatch):
    from src import config as app_config
    from src.configuration.feishu_credentials import FeishuCredentialConfigError
    from src.service import auth as service_auth

    args, paths = _fixture_paths(tmp_path, monkeypatch)
    keychain_reads: list[str] = []

    def _fake_keychain_read(*, key: str, credential_name: str):
        keychain_reads.append(credential_name)
        if credential_name == "pm-lynx-api-token":
            return "keychain-write-token"
        raise FeishuCredentialConfigError("keychain_unavailable", key)

    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(paths["config"]))
    monkeypatch.setenv("PM_CREDENTIAL_BACKEND", "keychain")
    monkeypatch.setenv("PM_KEYCHAIN_FILE", str(paths["keychain"]))
    for env_key in (
        "PM_LYNX_API_TOKEN",
        "PM_LYNX_API_SECONDARY_TOKEN",
        "PM_LYNX_API_READ_TOKEN",
        "PM_LYNX_API_READ_SECONDARY_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setattr(app_config, "read_keychain_credential", _fake_keychain_read)

    # 1. Empty placeholder in YAML is rejected by both install_macos and runtime Keychain resolution.
    paths["config"].write_text(
        "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n    token: ''\n",
        encoding="utf-8",
    )
    app_config.reload_config()
    with pytest.raises(install_macos.InstallError, match="service.lynx_api.token"):
        install_macos.build_plan(args)
    with pytest.raises(FeishuCredentialConfigError) as runtime_exc:
        service_auth.resolve_lynx_tokens()
    assert runtime_exc.value.code == "insecure_secret_source"
    assert keychain_reads == []

    # 2. Removing the YAML token key is accepted by install_macos and reads cleanly from Keychain.
    paths["config"].write_text(
        "storage:\n  backend: sqlite\nservice:\n  lynx_api:\n    enabled: true\n"
        "    bind_host: 100.64.0.10\n    bind_port: 8766\n",
        encoding="utf-8",
    )
    app_config.reload_config()
    _, rendered = install_macos.build_plan(args)
    assert "api" in rendered
    write_tokens, read_tokens = service_auth.resolve_lynx_tokens()
    assert write_tokens == ("keychain-write-token",)
    assert read_tokens == ()
    assert "pm-lynx-api-token" in keychain_reads
    app_config._cached_config = None


def test_macos_sqlite_preflight_skips_events_status_and_executes_cleanly(tmp_path, monkeypatch):
    import os
    import subprocess
    from src.storage.sqlite import init_sqlite_storage

    repo_root = Path(__file__).resolve().parents[1]
    args, paths = _fixture_paths(tmp_path, monkeypatch)
    # Wire real repo scripts + real Python symlink into a temp app checkout so rendered preflight executes for real.
    app = paths["app"]
    venv_python = app / ".venv/bin/python"
    venv_python.unlink()
    venv_python.symlink_to(sys.executable)
    (app / "pm").write_text(
        f"#!/usr/bin/env bash\nset -euo pipefail\nexport PYTHONPATH=\"{repo_root}\"\n"
        f"exec \"{sys.executable}\" \"{repo_root / 'scripts' / 'pm.py'}\" \"$@\"\n",
        encoding="utf-8",
    )
    (app / "pm").chmod(0o700)
    (app / "scripts" / "macos_preflight.sh").write_text(
        (repo_root / "scripts" / "macos_preflight.sh").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (app / "scripts" / "macos_preflight.sh").chmod(0o700)

    init_res = init_sqlite_storage(
        cutover_date="2026-01-01",
        data_dir=paths["data"],
        confirm=True,
    )
    assert init_res["success"] is True

    # 1. SQLite with Feishu notifications disabled -> preflight runs config doctor --json (no events status) and exits 0.
    paths["config"].write_text(
        "account: lx\n"
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: false\n"
        "cash_flow:\n"
        "  effects:\n"
        "    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    _, rendered_no_notif = install_macos.build_plan(args)
    preflight_no_notif = plistlib.loads(rendered_no_notif["preflight"])
    assert preflight_no_notif["ProgramArguments"] == [
        str(app / "pm"),
        "config",
        "doctor",
        "--json",
    ]
    assert "PM_REQUIRE_SECURE_FEISHU_CREDENTIALS" not in preflight_no_notif["EnvironmentVariables"]

    clean_base = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONDONTWRITEBYTECODE": "1"}
    proc_ok = subprocess.run(
        preflight_no_notif["ProgramArguments"],
        cwd=app,
        env={**clean_base, **preflight_no_notif["EnvironmentVariables"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    doctor_ok = json.loads(proc_ok.stdout)
    assert doctor_ok["success"] is True
    assert doctor_ok["storage_backend"] == "sqlite"
    assert doctor_ok["sqlite_schema_version"] == 1

    # Direct invocation of macos_preflight.sh on SQLite also skips events status and exits 0.
    script_proc = subprocess.run(
        ["/bin/bash", str(app / "scripts" / "macos_preflight.sh")],
        cwd=app,
        env={**clean_base, **preflight_no_notif["EnvironmentVariables"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert script_proc.returncode == 0, script_proc.stdout + script_proc.stderr
    assert json.loads(script_proc.stdout)["storage_backend"] == "sqlite"

    # 2. SQLite with Feishu notifications enabled -> requires secure Feishu agent cred (not events status!).
    paths["config"].write_text(
        "account: lx\n"
        "storage:\n"
        "  backend: sqlite\n"
        "notifications:\n"
        "  feishu:\n"
        "    enabled: true\n"
        "feishu:\n"
        "  agent:\n"
        "    app_id: cli_agent\n"
        "    open_id: ou_operator\n"
        "cash_flow:\n"
        "  effects:\n"
        "    cutover_date: '2026-01-01'\n",
        encoding="utf-8",
    )
    _, rendered_with_notif = install_macos.build_plan(args)
    preflight_with_notif = plistlib.loads(rendered_with_notif["preflight"])
    assert preflight_with_notif["ProgramArguments"] == [
        str(app / "pm"),
        "config",
        "doctor",
        "--require-secure-feishu",
        "--json",
    ]
    assert preflight_with_notif["EnvironmentVariables"]["PM_REQUIRE_SECURE_FEISHU_CREDENTIALS"] == "1"
    proc_notif_missing_secret = subprocess.run(
        preflight_with_notif["ProgramArguments"],
        cwd=app,
        env={**clean_base, **preflight_with_notif["EnvironmentVariables"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_notif_missing_secret.returncode != 0
    assert "FEISHU_BACKEND_REQUIRED" not in proc_notif_missing_secret.stdout + proc_notif_missing_secret.stderr
    notif_payload = json.loads(proc_notif_missing_secret.stdout)
    assert notif_payload["storage_backend"] == "sqlite"
    assert any(issue.get("key") == "feishu.agent.app_secret" for issue in notif_payload["issues"])

    # 3. Feishu backend -> keeps macos_preflight.sh (which runs doctor + events status).
    paths["config"].write_text(
        "storage:\n  backend: feishu\nfeishu:\n  agent:\n    app_id: cli_test\n",
        encoding="utf-8",
    )
    _, rendered_feishu = install_macos.build_plan(args)
    preflight_feishu = plistlib.loads(rendered_feishu["preflight"])
    assert preflight_feishu["ProgramArguments"] == ["/bin/bash", str(app / "scripts/macos_preflight.sh")]
    assert preflight_feishu["EnvironmentVariables"]["PM_REQUIRE_SECURE_FEISHU_CREDENTIALS"] == "1"

    # Execute macos_preflight.sh against a stub pm returning storage_backend=feishu to prove events status runs.
    invocations_log = tmp_path / "feishu-preflight-calls.log"
    (app / "pm").write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"printf '%s\\n' \"$*\" >> \"{invocations_log}\"\n"
        "if [[ \"$1\" == \"config\" ]]; then\n"
        "  printf '{\"success\": true, \"storage_backend\": \"feishu\"}\\n'\n"
        "else\n"
        "  printf '{\"success\": true, \"status\": \"ready\"}\\n'\n"
        "fi\n",
        encoding="utf-8",
    )
    (app / "pm").chmod(0o700)
    feishu_script_proc = subprocess.run(
        preflight_feishu["ProgramArguments"],
        cwd=app,
        env={**clean_base, **preflight_feishu["EnvironmentVariables"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert feishu_script_proc.returncode == 0, feishu_script_proc.stdout + feishu_script_proc.stderr
    logged = invocations_log.read_text(encoding="utf-8").splitlines()
    assert logged == [
        "config doctor --require-secure-feishu --json",
        "events status --json",
    ]


@pytest.mark.parametrize(
    "yaml_body,expected_key",
    [
        ("storage.backend: sqlite\n", "storage.backend"),
        ("storage:\n  backend: sqlite\nnotifications.feishu.enabled: false\n", "notifications.feishu.enabled"),
        ("storage:\n  backend: sqlite\nservice.backup_quiesce.enabled: true\n", "service.backup_quiesce.enabled"),
        ("storage:\n  backend: sqlite\nnotifications:\n  feishu.enabled: false\n", "notifications.feishu.enabled"),
    ],
)
def test_install_macos_rejects_flat_dotted_deployment_yaml_keys_matching_runtime(
    tmp_path,
    monkeypatch,
    yaml_body,
    expected_key,
):
    import yaml

    from src import config as app_config

    args, paths = _fixture_paths(tmp_path, monkeypatch)
    paths["config"].write_text(yaml_body, encoding="utf-8")
    parsed = yaml.safe_load(yaml_body)
    assert install_macos._yaml_nested_value(parsed, *expected_key.split(".")) is None

    # Confirm runtime src.config ignores flat dotted keys.
    monkeypatch.setattr(app_config, "_cached_config", None)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(paths["config"]))
    for env_k in (
        "PM_STORAGE_BACKEND",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_BACKUP_ONLINE_QUIESCE_ENABLED",
    ):
        monkeypatch.delenv(env_k, raising=False)
    app_config.reload_config()
    if expected_key == "storage.backend":
        assert app_config.get_storage_backend() == "feishu"
    if expected_key == "service.backup_quiesce.enabled":
        assert app_config.get_backup_online_quiesce_enabled() is False
    app_config._cached_config = None

    with pytest.raises(install_macos.InstallError, match="unsupported dotted YAML key"):
        install_macos._deployment_profile(parsed)
    with pytest.raises(install_macos.InstallError, match="unsupported dotted YAML key"):
        install_macos.build_plan(args)
