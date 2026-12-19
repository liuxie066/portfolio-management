"""Exercise the shipped archive and bootstrap without network or system writes."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import jsonschema
import pytest

from scripts import publish_release as publisher
from scripts.build_release_package import build

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    directory = tmp_path_factory.mktemp("runtime-package")
    repository = directory / "repository"
    repository.mkdir()
    # Include current edits as well as committed files, without local ignored data.
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
    ).decode().split("\0")
    for relative in set(tracked) - {""}:
        source = ROOT / relative
        if source.is_file():
            destination = repository / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
    (repository / "future-development-file.md").write_text("Not part of the runtime.\n")
    subprocess.run(["git", "init", "--initial-branch=main", str(repository)], check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Package Test", "-c", "user.email=package@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-m", "Package fixture"],
        cwd=repository, check=True, capture_output=True,
    )
    archive, checksums = build(repository, directory / "dist")
    return repository, archive, checksums


def test_runtime_archive_excludes_development_and_unknown_root_files(package, tmp_path):
    _, archive, checksums = package
    version = (ROOT / "VERSION").read_text().strip()
    assert checksums.read_text() == f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n"
    with tarfile.open(archive) as source:
        source.extractall(tmp_path, filter="data")
        paths = {m.name.split("/", 1)[1] for m in source.getmembers() if m.isfile()}
    assert not any(path.startswith(("tests/", "docs/gateflow/", "docs/reviews/", "decisions/", ".")) for path in paths)
    assert not paths & {
        "AGENTS.md",
        "LESSONS.md",
        "future-development-file.md",
        "scripts/publish_release.py",
        "scripts/export_om_openapi.py",
        "scripts/export_lynx_openapi.py",
        "contracts/om-api/v1.openapi.json",
        "contracts/lynx-api/v1.openapi.json",
    }
    assert {
        "scripts/migrate_feishu_to_sqlite.py",
        "scripts/serve_web.py",
        "src/storage/sqlite/storage.py",
        "src/storage/sqlite/backup.py",
        "src/service/lynx_http.py",
        "src/service/auth.py",
        "src/web/app.py",
        "src/web/auth.py",
        "src/web/config.py",
        "src/web/network.py",
        "src/web/templates/base.html",
        "src/web/templates/login.html",
        "src/web/templates/index.html",
        "src/web/static/theme.css",
        "src/web/static/site.css",
        "src/web/static/site.js",
        "src/web/static/favicon.svg",
        "src/web/static/media/shore.mp4",
        "src/web/static/media/shore-poster.jpg",
        "src/web/static/media/LICENSE_SOURCE.md",
        "src/maintenance/sqlite_migration.py",
    } <= paths
    runtime = tmp_path / f"portfolio-management-{version}"
    schema = runtime / "contracts/quality-monitoring/quality_status.v1.schema.json"
    jsonschema.Draft202012Validator.check_schema(json.loads(schema.read_text()))
    assert (runtime / "docs/schema.md").is_file()
    assert os.access(runtime / "pm", os.X_OK)
    assert os.access(runtime / "scripts/portfolio_scheduled_job.sh", os.X_OK)
    environment = {**os.environ, "PORTFOLIO_CONFIG_FILE": str(runtime / "config.yaml"),
                   "PM_DATA_DIR": str(tmp_path / "state")}
    for arguments in (["--help"], ["config", "init", "--apply", "--confirm", "--json"]):
        result = subprocess.run(
            [sys.executable, str(runtime / "scripts/pm.py"), *arguments],
            cwd=runtime, env=environment, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    assert (runtime / "config.yaml").read_bytes() == (runtime / "config.example.yaml").read_bytes()


@pytest.fixture
def bootstrap(package, tmp_path):
    _, archive, checksums = package
    tools = tmp_path / "bin"
    tools.mkdir()
    curl = tools / "curl"
    curl.write_text(f"""#!{sys.executable}
import os
from pathlib import Path
import shutil
import sys
args = sys.argv[1:]
with open(os.environ['DOWNLOAD_LOG'], 'a') as log:
    log.write(repr(args) + '\\n')
if '%{{url_effective}}' in args:
    print('https://github.com/example/runtime/releases/tag/v' + os.environ['PACKAGE_VERSION'], end='')
else:
    url = next(arg for arg in args if arg.startswith('https://'))
    source = os.environ['PACKAGE_ARCHIVE'] if url.endswith('.tar.gz') else os.environ['PACKAGE_CHECKSUMS']
    shutil.copyfile(source, args[args.index('-o') + 1])
""")
    curl.chmod(0o755)
    python = tools / "bootstrap-python"
    python.write_text(f"""#!{sys.executable}
import json
import os
from pathlib import Path
import sys
if sys.argv[1:3] == ['-m', 'venv']:
    binary = Path(sys.argv[3]) / 'bin/python'
    binary.parent.mkdir(parents=True, exist_ok=True)
    (binary.parent.parent / 'pyvenv.cfg').write_text('home = fixture')
    if not binary.exists():
        binary.symlink_to(Path(__file__).resolve())
elif sys.argv[1:3] == ['-m', 'pip']:
    with open(os.environ['PIP_LOG'], 'a') as log:
        log.write(json.dumps(sys.argv[3:]) + '\\n')
    if 'install' in sys.argv and os.environ.get('FAIL_PIP'):
        raise SystemExit(1)
elif sys.argv[1].endswith('/scripts/install_linux.py'):
    Path(os.environ['ASSET_LOG']).write_text(json.dumps(sys.argv[1:]))
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
""")
    python.chmod(0o755)
    environment = {**os.environ, "PATH": str(tools) + os.pathsep + os.environ["PATH"],
                   "PACKAGE_VERSION": (ROOT / "VERSION").read_text().strip(),
                   "PACKAGE_ARCHIVE": str(archive), "PACKAGE_CHECKSUMS": str(checksums),
                   "DOWNLOAD_LOG": str(tmp_path / "downloads"), "ASSET_LOG": str(tmp_path / "assets"),
                   "PIP_LOG": str(tmp_path / "pip")}
    for name in list(environment):
        if name.startswith("PORTFOLIO_"):
            environment.pop(name)
    app = tmp_path / "installed"

    def invoke(*extra):
        return subprocess.run(
            ["bash", str(ROOT / "scripts/install.sh"), "--dir", str(app),
             "--python", str(python), *extra], cwd=tmp_path,
            env=environment, capture_output=True, text=True, check=False,
        )
    return invoke, app, environment


def test_default_installer_downloads_verified_runtime_and_preserves_local_files(bootstrap):
    invoke, app, environment = bootstrap
    result = invoke()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (app / ".git").exists()
    assert not (app / "tests").exists()
    assert not (app / "docs/gateflow").exists()
    assert (app / "scripts/serve.py").is_file()
    assert Path(environment["ASSET_LOG"]).is_file()
    (app / "config.yaml").write_text("operator configuration\n")
    (app / ".data").mkdir()
    (app / ".data/state").write_text("operator state\n")
    result = invoke("--ref", "v" + environment["PACKAGE_VERSION"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / "config.yaml").read_text() == "operator configuration\n"
    assert (app / ".data/state").read_text() == "operator state\n"


@pytest.mark.parametrize("missing", [False, True])
def test_offline_preparation_never_applies_services(bootstrap, tmp_path, missing):
    invoke, app, environment = bootstrap
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    if missing:
        environment["FAIL_PIP"] = "1"
    result = invoke("--ref", "v" + environment["PACKAGE_VERSION"], "--prepare-offline", str(wheels))
    assert (result.returncode != 0) is missing, result.stderr
    assert not Path(environment["ASSET_LOG"]).exists()
    calls = [json.loads(line) for line in Path(environment["PIP_LOG"]).read_text().splitlines()]
    assert "--no-index" in calls[0] and "--only-binary=:all:" in calls[0]
    assert str(wheels) in calls[0]
    assert len(calls) == (1 if missing else 2)
    if not missing:
        assert calls[1][-1] == "check"
        receipt = json.loads((app / ".pm-prepared-release.json").read_text())
        assert receipt["status"] == "prepared"
        assert receipt["version"] == environment["PACKAGE_VERSION"]
        assert receipt["package_sha256"] == hashlib.sha256(Path(environment["PACKAGE_ARCHIVE"]).read_bytes()).hexdigest()
        assert receipt["files"]["scripts/pm.py"] == hashlib.sha256((app / "scripts/pm.py").read_bytes()).hexdigest()
        assert receipt["venv_config_sha256"] == hashlib.sha256((app / ".venv/pyvenv.cfg").read_bytes()).hexdigest()
    else:
        assert json.loads((app / ".pm-prepared-release.json").read_text())["status"] == "source_verified"
    repeat = invoke("--ref", "v" + environment["PACKAGE_VERSION"], "--prepare-offline", str(wheels))
    assert repeat.returncode != 0
    assert not Path(environment["ASSET_LOG"]).exists()


def test_checksum_failure_never_installs_or_runs_assets(bootstrap, tmp_path):
    invoke, app, environment = bootstrap
    damaged = tmp_path / "bad-checksums"
    damaged.write_text("0" * 64 + "  " + Path(environment["PACKAGE_ARCHIVE"]).name + "\n")
    environment["PACKAGE_CHECKSUMS"] = str(damaged)
    result = invoke()
    assert result.returncode != 0
    assert "checksum mismatch" in result.stderr
    assert not app.exists()
    assert not Path(environment["ASSET_LOG"]).exists()


def test_runtime_mode_refuses_source_checkout_without_mutation(bootstrap):
    invoke, app, environment = bootstrap
    app.mkdir()
    (app / ".git").mkdir()
    result = invoke()
    assert result.returncode != 0
    assert "--source explicitly" in result.stderr
    assert not Path(environment["DOWNLOAD_LOG"]).exists()


def test_full_source_checkout_requires_explicit_source_option(package, bootstrap):
    repository, _, _ = package
    invoke, app, environment = bootstrap
    result = invoke("--source", "--repo", str(repository), "--ref", "main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert (app / ".git").is_dir()
    assert (app / "tests").is_dir()
    assert not Path(environment["DOWNLOAD_LOG"]).exists()


@pytest.mark.parametrize("remote_assets", [None, [], [{"name": "unexpected", "size": 1}]])
def test_public_release_with_incomplete_assets_is_not_accepted(package, remote_assets):
    _, archive, checksums = package
    sha = "a" * 40
    tag = "v" + (ROOT / "VERSION").read_text().strip()

    class Reads:
        def get(self, path, *, missing=False):
            if path.startswith("/git/ref/"):
                return {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
            return {"tag_name": tag, "draft": False, "assets": remote_assets}

    with pytest.raises(publisher.ReleaseError, match="release assets"):
        publisher.publish(reads=Reads(), mutate=lambda command: pytest.fail("unexpected mutation"),
                          repo="example/runtime", tag=tag, expected_sha=sha, head_sha=sha,
                          version=tag[1:], assets=(archive, checksums))


def test_publisher_attaches_and_reads_back_exact_built_assets(package):
    _, archive, checksums = package
    assets = (archive, checksums)
    metadata = publisher._asset_metadata(assets)
    sha = "a" * 40
    tag = "v" + (ROOT / "VERSION").read_text().strip()
    calls = []

    class Reads:
        def get(self, path, *, missing=False):
            if path.startswith("/git/ref/"):
                return {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
            if path.startswith("/releases?"):
                return []
            if not calls:
                return None
            return {"tag_name": tag, "draft": False, "assets": metadata}

    result = publisher.publish(reads=Reads(), mutate=calls.append, repo="example/runtime", tag=tag,
                               expected_sha=sha, head_sha=sha, version=tag[1:], assets=assets)
    assert result == "verified-public"
    assert calls[0][-2:] == [str(archive), str(checksums)]


def test_quality_contract_workflow_enforces_both_om_and_lynx_openapi_checks():
    workflow = (ROOT / ".github/workflows/quality-contract.yml").read_text(encoding="utf-8")
    assert "python -m scripts.export_om_openapi --check" in workflow
    assert "python -m scripts.export_lynx_openapi --check" in workflow
    assert "tests/test_lynx_auth_boundary.py" in workflow
    assert "tests/test_release_package.py" in workflow


def test_config_example_has_non_secret_sqlite_and_lynx_sections():
    import yaml

    raw = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    assert parsed["storage"] == {"backend": "feishu", "sqlite": {"path": ""}}
    assert parsed["notifications"] == {"feishu": {"enabled": True}}
    assert parsed["service"]["backup_quiesce"] == {"enabled": False}
    assert parsed["service"]["lynx_api"] == {
        "enabled": False,
        "bind_host": "",
        "bind_port": 8766,
        "allowed_cidrs": ["127.0.0.1/32", "::1/128", "100.64.0.0/10"],
    }
    assert "app_secret:" not in raw
    for forbidden_key in ("token", "secondary_token", "read_token", "read_secondary_token"):
        assert forbidden_key not in parsed["service"]["lynx_api"]
