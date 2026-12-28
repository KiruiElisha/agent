from __future__ import annotations

import importlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

import agent
import agent.exceptions


class TestCheckVersion(unittest.TestCase):
    def test_check_version(self):
        from agent.builder import ValidationManager

        cases = [
            # python requires-python (SimpleSpec syntax)
            ("3.11.0", ">=3.10", True),
            ("3.9.0", ">=3.10", False),
            ("3.11", ">=3.10,<3.13", True),
            ("3.13", ">=3.10,<3.13", False),
            # node engines (npm syntax)
            ("18.16.0", ">=18", True),
            ("16.20.0", ">=18", False),
            ("18.16.0", "^18.0.0", True),
            ("20.1.0", "^18.0.0", False),
            ("18.16.0", ">=18 <21", True),
            ("22.0.0", ">=18 <21", False),
            ("18.16.0", "18.x", True),
            ("20.0.0", "18.x", False),
            ("20.0.0", "20 || 22", True),
            ("21.0.0", "20 || 22", False),
            ("18.16.0", "*", True),
        ]

        for actual, expected, want in cases:
            with self.subTest(actual=actual, expected=expected):
                self.assertEqual(ValidationManager.check_version(actual, expected), want)


class TestOptionalFrappeDependencies(unittest.TestCase):
    def validate(self, whatsapp_version: str | None):
        from agent.builder import ValidationManager

        manager = ValidationManager.__new__(ValidationManager)
        helpdesk = {"tool": {"bench": {"optional-frappe-dependencies": {"whatsapp": ">=1.7.0,<2.0.0"}}}}
        manager.pmf = {"helpdesk": {"repo_path": "", "pyproject": helpdesk, "packagejsons": []}}
        if whatsapp_version:
            whatsapp = {"project": {"version": whatsapp_version}}
            manager.pmf["whatsapp"] = {"repo_path": "", "pyproject": whatsapp, "packagejsons": []}
        manager._validate_frappe_dependencies()

    def test_optional_app_in_range_or_not_on_the_bench_passes(self):
        self.validate("1.8.0")
        self.validate(None)

    def test_optional_app_out_of_range_fails_the_build(self):
        for version in ("1.6.1", "2.0.0"):
            with self.subTest(version=version), self.assertRaises(Exception) as raised:
                self.validate(version)
            self.assertEqual(
                raised.exception.args,
                ("Incompatible app version found", "helpdesk", "whatsapp", version, ">=1.7.0,<2.0.0"),
            )


class TestBuildContext(unittest.TestCase):
    def test_build_context_includes_the_asset_store_script(self):
        from agent.builder import ContextManager

        build_config_path = os.path.join(os.path.dirname(agent.__file__), "build_configs")
        with tempfile.TemporaryDirectory() as build_directory:
            context = SimpleNamespace(build_config_path=build_config_path, build_directory=build_directory)
            ContextManager._copy_build_config_files(context)
            self.assertTrue(os.path.isfile(os.path.join(build_directory, "get_cached_app.py")))
            self.assertTrue(os.path.isfile(os.path.join(build_directory, "run_hooks.py")))


class TestStoredAssetsInBuildContext(unittest.TestCase):
    def test_stored_assets_are_downloaded_into_the_build_context(self):
        from agent.builder import ContextManager

        def download(url, path):
            with open(path, "wb") as f:
                f.write(b"partial")
            if url == "https://store/insights":
                raise requests.ConnectionError("store unreachable")

        with tempfile.TemporaryDirectory() as build_directory:
            context = SimpleNamespace(
                build_directory=build_directory,
                clone_instructions=[{"app": "frappe"}, {"app": "builder"}, {"app": "insights"}],
                asset_store=[
                    {"app": "builder", "hash": "a", "download_url": "https://store/builder"},
                    {"app": "insights", "hash": "b", "download_url": "https://store/insights"},
                ],
            )
            with patch("agent.builder.download_file", side_effect=download):
                ContextManager._add_stored_assets(context)

            stored = os.path.join(build_directory, "stored_assets")
            self.assertEqual(sorted(os.listdir(stored)), ["builder", "frappe", "insights"])
            self.assertTrue(os.path.isfile(os.path.join(stored, "builder", "assets.tar.gz")))
            # A failed download leaves nothing behind, so the build builds the assets itself
            self.assertEqual(os.listdir(os.path.join(stored, "insights")), [])


class TestAssetUploadAfterBuild(unittest.TestCase):
    def get_builder(self, asset_store: list[dict]) -> SimpleNamespace:
        return SimpleNamespace(asset_store=asset_store, data={}, _get_image_name=lambda: "repo:tag")

    def test_failed_build_uploads_nothing(self):
        from agent.builder import ImageBuilder

        builder = SimpleNamespace(
            _build_image=lambda context_tar_filepath: None,
            build_failed=True,
            data={},
            _upload_built_assets=MagicMock(),
        )
        ImageBuilder._build_and_push(builder, "context.tar.gz")
        builder._upload_built_assets.assert_not_called()

    def test_only_assets_with_an_upload_url_are_uploaded_from_the_image(self):
        from agent.builder import ImageBuilder

        builder = self.get_builder(
            [
                {"app": "builder", "hash": "a", "upload_url": "https://store/put/builder"},
                {"app": "insights", "hash": "b", "upload_url": "https://store/put/insights"},
                {"app": "crm", "hash": "c", "download_url": "https://store/get/crm"},
            ]
        )

        def upload(container, app, upload_url):
            if app == "insights":
                raise requests.ConnectionError("store unreachable")

        client = MagicMock()
        with patch("agent.builder.docker.from_env", return_value=client), patch(
            "agent.builder.upload_app_assets", side_effect=upload
        ) as upload_app_assets:
            ImageBuilder._upload_built_assets(builder)

        client.containers.create.assert_called_once_with("repo:tag", command="true")
        self.assertEqual([c.args[1] for c in upload_app_assets.call_args_list], ["builder", "insights"])
        self.assertEqual(builder.data["asset_store"]["builder"], "Uploaded")
        self.assertTrue(builder.data["asset_store"]["insights"].startswith("Failed"))
        client.containers.create.return_value.remove.assert_called_once_with(force=True)


def import_get_cached_app():
    """Import the build script without bench installed or build arguments."""
    bench_cli = ModuleType("bench.cli")
    bench_cli.change_working_directory = lambda: None
    stubs = {"bench": ModuleType("bench"), "bench.cli": bench_cli}
    argv = ["get_cached_app.py", "builder", "hash"]
    with patch.dict(sys.modules, stubs), patch.object(sys, "argv", argv):
        return importlib.import_module("agent.build_configs.get_cached_app")


class TestGetCachedApp(unittest.TestCase):
    def setUp(self):
        self.script = import_get_cached_app()
        self.bench = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.bench)
        # extract_assets changes into the bench, which is deleted after the test
        self.addCleanup(os.chdir, os.getcwd())
        os.makedirs(os.path.join(self.bench, "sites", "assets"))
        self.app_node_modules = os.path.join(self.bench, "apps", "builder", "node_modules")
        os.makedirs(os.path.join(self.app_node_modules, "vue"))
        self.public = os.path.join(self.bench, "apps", "builder", "builder", "public")
        self.write(os.path.join(self.public, "frontend", "index.html"), "old")
        self.assets = os.path.join(self.bench, "sites", "assets", "builder")
        os.symlink(self.public, self.assets)

    def write(self, path: str, content: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def make_tarball(self, files: dict[str, str]) -> str:
        source = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, source)
        tarball = os.path.join(source, "assets.tar.gz")
        with tarfile.open(tarball, "w:gz") as tar:
            for name, content in files.items():
                path = os.path.join(source, "files", name.replace("/", "_"))
                self.write(path, content)
                tar.add(path, arcname=name)
        return tarball

    def extract(self, tarball: str):
        with patch.object(self.script, "change_working_directory", lambda: os.chdir(self.bench)):
            self.script.extract_assets("builder", tarball)

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "needs tarfile extraction filters")
    def test_stored_assets_replace_the_app_public_folder(self):
        # The build packs changed files relative to apps/<app>
        self.extract(self.make_tarball({"builder/public/frontend/index.html": "stored"}))

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "stored")
        self.assertEqual(os.readlink(self.assets), self.public)
        self.assertEqual(os.readlink(os.path.join(self.public, "node_modules")), self.app_node_modules)

    def test_truncated_stored_assets_are_refused(self):
        tarball = self.make_tarball({"builder/frontend/index.html": "stored" * 10000})
        with open(tarball, "r+b") as f:
            f.truncate(os.path.getsize(tarball) // 2)

        with self.assertRaises(self.script.UNUSABLE_ARCHIVE_ERRORS):
            self.extract(tarball)

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "old")

    def test_stored_assets_that_write_outside_their_folder_are_refused(self):
        tarball = self.make_tarball(
            {"builder/frontend/index.html": "stored", "../../apps/builder/hooks.py": "x"}
        )

        with self.assertRaises(self.script.UNUSABLE_ARCHIVE_ERRORS):
            self.extract(tarball)

        with open(os.path.join(self.public, "frontend", "index.html")) as f:
            self.assertEqual(f.read(), "old")
        self.assertFalse(os.path.exists(os.path.join(self.bench, "apps", "builder", "hooks.py")))


class TestPatchBuildStoredAssets(unittest.TestCase):
    def get_builder(self, ui_changed: bool = True):
        from agent.builder import PatchImageBuilder

        builder = PatchImageBuilder.__new__(PatchImageBuilder)
        builder.container_name = "patch-build-x"
        builder.output = {"build": [], "push": []}
        builder.execute = MagicMock(return_value={"output": ""})
        builder._docker_exec = MagicMock(return_value="")
        builder._has_changes = MagicMock(return_value=False)
        builder._has_dependency_changes = MagicMock(return_value=False)
        builder._has_ui_changes = MagicMock(return_value=ui_changed)
        builder._bench_build_app = MagicMock()
        return builder

    def test_ui_change_extracts_stored_assets_instead_of_building(self):
        builder = self.get_builder()
        with patch("agent.builder.download_file") as download:
            builder._pull_app({"app": "hrms", "url": "u", "hash": "new", "assets_url": "https://store/hrms"})

        self.assertEqual(download.call_args.args[0], "https://store/hrms")
        builder._bench_build_app.assert_not_called()
        copied = builder.execute.call_args.args[0]
        self.assertTrue(copied.startswith("docker cp "))
        self.assertTrue(copied.endswith("patch-build-x:/tmp/hrms-assets.tar.gz"))
        extract = shlex.split(builder._docker_exec.call_args.args[0])[-1]
        self.assertIn("get_cached_app.py", extract)
        self.assertIn("extract_assets('hrms', '/tmp/hrms-assets.tar.gz')", extract)

    def test_ui_change_without_stored_assets_builds_them(self):
        builder = self.get_builder()
        builder._pull_app({"app": "hrms", "url": "u", "hash": "new"})
        builder._bench_build_app.assert_called_once_with("hrms")

    def test_stored_assets_that_fail_to_download_are_built_instead(self):
        builder = self.get_builder()
        with patch("agent.builder.download_file", side_effect=requests.ConnectionError("store unreachable")):
            builder._pull_app({"app": "hrms", "url": "u", "hash": "new", "assets_url": "https://store/hrms"})
        builder._bench_build_app.assert_called_once_with("hrms")
        self.assertIn("Stored assets for hrms not used", builder.output["build"][-1])


class TestPatchBuildAgainstRealRepository(unittest.TestCase):
    """Runs the container's commands on this machine, in a bench folder with one app"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = directory.name
        self.bench = os.path.join(self.root, "frappe-bench")
        self.app = os.path.join(self.bench, "apps", "crm")
        self.assets = os.path.join(self.bench, "sites", "assets")
        os.makedirs(self.assets)
        self.commands: list[str] = []
        self.write(f"{self.root}/tools/bench/cli.py", "import os\ndef change_working_directory(): pass\n")
        self.write(f"{self.root}/tools/bench/__init__.py", "")
        self.write(f"{self.app}/pyproject.toml", '[project]\nname = "crm"\n')
        self.write(f"{self.app}/crm/api.py", "")
        self.git("init", "-q")
        self.old = self.commit({})

    def write(self, path: str, content: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.check_output(["git", "-C", self.app, *identity, *args], text=True).strip()

    def commit(self, files: dict[str, str]) -> str:
        for path, content in files.items():
            self.write(f"{self.app}/{path}", content)
        self.git("add", "-A")
        self.git("commit", "-qm", "change", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def run_here(self, command: str, publish: bool = True) -> str:
        if " bench " in command or " -m pip " in command:
            self.commands.append(command)
            return ""
        script = os.path.join(os.path.dirname(agent.__file__), "build_configs", "get_cached_app.py")
        command = command.replace("/home/frappe/frappe-bench", self.bench)
        command = command.replace("/usr/local/bin/get_cached_app.py", script)
        env = {**os.environ, "PYTHON_VERSION": "3", "PYTHONPATH": f"{self.root}/tools"}
        result = subprocess.run(["bash", "-c", command], capture_output=True, text=True, env=env)
        if result.returncode:
            raise Exception(result.stderr)
        return result.stdout

    def patch_to(self, new: str, **app_info):
        from agent.builder import PatchImageBuilder

        self.git("checkout", "-q", self.old)
        builder = PatchImageBuilder.__new__(PatchImageBuilder)
        builder.container_name = "patch-build-x"
        builder.output = {"build": [], "push": []}
        builder.publish_data = MagicMock()
        builder._docker_exec = self.run_here
        builder._pull_app({"app": "crm", "url": self.app, "hash": new, **app_info})
        return builder

    def test_python_only_change_runs_no_frontend_or_pip_step(self):
        self.patch_to(
            self.commit(
                {
                    "crm/api.py": "x = 1",
                    "crm/crm/doctype/lead/lead.json": "{}",
                    "crm/www/portal.html": "<p>",
                    "README.md": "x",
                }
            )
        )
        self.assertEqual(self.commands, [])
        self.assertEqual(self.git("show", "HEAD:crm/api.py"), "x = 1")

    def test_every_kind_of_frontend_file_rebuilds_the_app(self):
        for path in (
            "frontend/src/main.ts",
            "crm/public/css/crm.css",
            "crm/public/scss/crm.bundle.scss",
            "frontend/src/logo.svg",
            "frontend/src/locale/en.json",
            "frontend/index.html",
            "crm/public/js/crm.bundle.js",
        ):
            with self.subTest(path=path):
                self.commands.clear()
                self.git("checkout", "-q", self.old)
                self.patch_to(self.commit({path: "x"}))
                self.assertIn("bench build --app crm", self.commands[-1])

    def test_new_javascript_package_is_installed_before_the_build(self):
        self.patch_to(self.commit({"package.json": "{}"}))
        self.assertIn("bench setup requirements --node crm", self.commands[0])
        self.assertIn("bench build --app crm", self.commands[1])

    def test_translation_change_is_compiled(self):
        self.patch_to(self.commit({"crm/locale/sw.po": "x"}))
        self.assertEqual(len(self.commands), 1)
        self.assertIn("bench compile-po-to-mo --app crm", self.commands[0])

    def test_new_system_package_is_refused_and_the_app_is_left_on_its_old_commit(self):
        new = self.commit({"pyproject.toml": '[tool.frappe-cloud]\napt-dependencies = ["ffmpeg"]\n'})
        with self.assertRaises(agent.exceptions.AgentException) as raised:
            self.patch_to(new)
        self.assertIn("crm now needs system packages (ffmpeg)", str(raised.exception.data))
        self.assertEqual(self.git("rev-parse", "HEAD"), self.old)

    def test_stored_assets_replace_the_old_bundle_in_the_assets_index(self):
        new = self.commit({"crm/public/js/crm.bundle.js": "new"})
        old_bundle = f"{self.app}/crm/public/dist/js/crm.bundle.OLD.js"
        self.write(old_bundle, "old")
        index = {
            "crm.bundle.js": "/assets/crm/dist/js/crm.bundle.OLD.js",
            "desk.bundle.js": "/assets/frappe/dist/js/desk.bundle.A.js",
        }
        self.write(f"{self.assets}/assets.json", json.dumps(index))
        built = f"{self.root}/built"
        self.write(f"{built}/crm/public/dist/js/crm.bundle.NEW.js", "new")
        self.git("checkout", "-q", self.old)

        def download(url, path):
            with tarfile.open(path, "w:gz") as tar:
                tar.add(f"{built}/crm", arcname="crm")

        def copy_into_container(builder, command, **kwargs):
            source, target = shlex.split(command)[-2:]
            shutil.copy(source, target.split(":")[1])
            self.addCleanup(os.remove, target.split(":")[1])

        with patch("agent.builder.download_file", side_effect=download), patch(
            "agent.builder.PatchImageBuilder.execute", copy_into_container
        ):
            builder = self.patch_to(new, assets_url="https://store/crm")

        self.assertEqual(builder.output["build"], [])
        self.assertEqual(self.commands, [])
        with open(f"{self.assets}/assets.json") as f:
            index = json.load(f)
        self.assertEqual(index["crm.bundle.js"], "/assets/crm/dist/js/crm.bundle.NEW.js")
        self.assertEqual(index["desk.bundle.js"], "/assets/frappe/dist/js/desk.bundle.A.js")
        self.assertFalse(os.path.exists(old_bundle))


class TestParseAdditionalPackages(unittest.TestCase):
    def test_reads_legacy_and_tool_frappe_cloud_keys(self):
        from agent.builder import ContextManager

        pyproject = """
[tool.frappe-cloud]
apt-dependencies = ["poppler-utils", "libmagic1"]

[deploy.dependencies.apt]
packages = ["libmagic1", " ffmpeg "]
"""
        with tempfile.TemporaryDirectory() as build_directory:
            app_path = os.path.join(build_directory, "apps", "my_app")
            os.makedirs(app_path)
            with open(os.path.join(app_path, "pyproject.toml"), "w") as f:
                f.write(pyproject)

            context = SimpleNamespace(
                build_directory=build_directory,
                clone_instructions=[{"app": "my_app"}],
            )
            packages = ContextManager._parse_additional_packages(context)

        self.assertEqual(packages, ["libmagic1", "ffmpeg", "poppler-utils"])
