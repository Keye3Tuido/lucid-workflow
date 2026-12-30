import asyncio
import base64
import hashlib
import io
import json
import tarfile
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "lucid-workflow" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from update_skill import resolve_update, RELEASE_API, apply_package, fetch_latest_release, inspect_update, main, parse_version
from coordination.startup_update import StartupUpdate
from coordination.service_handoff import Candidate


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name).resolve()
        self.installed = self.base / "skills" / "lucid-workflow"
        self.installed.mkdir(parents=True)
        (self.installed / "VERSION").write_text("0.9.0\n", encoding="utf-8")
        (self.installed / "SKILL.md").write_text("old\n", encoding="utf-8")
        self.release = {
            "version": "v1.0.0",
            "asset_url": "https://github.com/Keye3Tuido/lucid-workflow/releases/download/v1.0.0/lucid-workflow.skill",
            "release_url": "https://github.com/Keye3Tuido/lucid-workflow/releases/tag/v1.0.0",
        }

    def tearDown(self):
        self.temporary.cleanup()

    def package(self, version="1.0.0", unsafe=False, installer=True):
        path = self.base / "lucid-workflow.skill"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("lucid-workflow/SKILL.md", "---\nname: lucid-workflow\ndescription: test\n---\n")
            archive.writestr("lucid-workflow/VERSION", version + "\n")
            archive.writestr("lucid-workflow/scripts/tool.py", "print('ok')\n")
            archive.writestr("lucid-workflow/scripts/install.py", "")
            archive.writestr("lucid-workflow/scripts/coordination/requirements.txt", "")
            if installer:
                archive.writestr("lucid-workflow/scripts/coordination/install_mcp.py", "")
            if unsafe:
                archive.writestr("../escape.txt", "bad\n")
        return path

    def test_version_compare_and_update_detection(self):
        self.assertLess(parse_version("0.9.0"), parse_version("v1.0.0"))
        status = inspect_update(self.installed, self.release)
        self.assertTrue(status["update_available"])
        (self.installed / "VERSION").write_text("1.0.0\n", encoding="utf-8")
        self.assertFalse(inspect_update(self.installed, self.release)["update_available"])

    def test_fetch_latest_release_uses_public_api(self):
        payload = {
            "tag_name": "v1.0.0",
            "html_url": self.release["release_url"],
            "assets": [
                {
                    "name": "lucid-workflow.skill",
                    "browser_download_url": self.release["asset_url"],
                }
            ],
        }
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload)
        with mock.patch("urllib.request.urlopen", return_value=response) as urlopen:
            release = fetch_latest_release()
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, RELEASE_API)
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 30)
        urlopen.assert_called_once()
        self.assertEqual(release, self.release)

    def test_registry_packages_and_ordered_fallback(self):
        skill = self.package().read_bytes()
        wheel = io.BytesIO()
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("lucid_workflow_payload/lucid-workflow.skill", skill)
        tgz = io.BytesIO()
        with tarfile.open(fileobj=tgz, mode="w:gz") as archive:
            member = tarfile.TarInfo("package/dist/lucid-workflow.skill")
            member.size = len(skill)
            archive.addfile(member, io.BytesIO(skill))
        wheel_url = "https://files.pythonhosted.org/packages/sample.whl"
        npm_url = "https://registry.npmjs.org/lucid-workflow-mcp/-/lucid-workflow-mcp-1.0.0.tgz"
        pypi = {"ownership": {"roles": [{"role": "Owner", "user": "Keye3Tuido"}]}, "info": {"version": "1.0.0"}, "urls": [{
            "filename": "lucid_workflow-1.0.0-py3-none-any.whl", "url": wheel_url,
            "digests": {"sha256": hashlib.sha256(wheel.getvalue()).hexdigest()}}]}
        integrity = base64.b64encode(hashlib.sha512(tgz.getvalue()).digest()).decode()
        npm = {"maintainers": [{"name": "keye3tuido"}], "dist-tags": {"latest": "1.0.0"},
               "versions": {"1.0.0": {"dist": {"tarball": npm_url, "integrity": "sha512-" + integrity}}}}
        for expected in ("pypi", "npm", "github"):
            with self.subTest(expected=expected):
                responses = [json.dumps(pypi).encode(), wheel.getvalue() if expected == "pypi" else b"corrupt"]
                if expected != "pypi":
                    responses.extend([json.dumps(npm).encode(), tgz.getvalue() if expected == "npm" else b"bad"])
                if expected == "github":
                    responses.append(skill)
                (self.installed / "VERSION").write_text("0.9.0")
                with (mock.patch("urllib.request.urlopen", side_effect=[io.BytesIO(r) for r in responses]) as fetch,
                      mock.patch("update_skill.fetch_latest_release", return_value=self.release) as github):
                    status = resolve_update(self.installed, "apply", self.base)
                    self.assertEqual(status["source"], expected)
                    self.assertEqual(fetch.call_count, len(responses))
                    self.assertEqual(github.called, expected == "github")
                    self.assertEqual((self.installed / "VERSION").read_text().strip(), "1.0.0")

    def test_foreign_registry_owners_fall_back_to_repository(self):
        metadata = [{"ownership": {"roles": [{"role": "Owner", "user": "other"}]}},
                    {"maintainers": [{"name": "other"}]}]
        with (mock.patch("urllib.request.urlopen", side_effect=[io.BytesIO(json.dumps(x).encode()) for x in metadata]),
              mock.patch("update_skill.fetch_latest_release", return_value=self.release)):
            status = resolve_update(self.installed, "check", self.base)
        self.assertEqual(status["source"], "github")

    def test_unavailable_sources_leave_installation_intact(self):
        with mock.patch("update_skill.registry_release", side_effect=OSError("offline")) as lookup:
            with self.assertRaisesRegex(ValueError, "pypi.*npm.*github"):
                resolve_update(self.installed, "apply", self.base)
            self.assertEqual(lookup.call_args_list, [mock.call(s) for s in ("pypi", "npm", "github")])
        self.assertEqual((self.installed / "VERSION").read_text().strip(), "0.9.0")

    def test_apply_preserves_backup_and_replaces_version(self):
        result = apply_package(self.package(), self.installed, "v1.0.0")
        self.assertEqual((self.installed / "VERSION").read_text(encoding="utf-8").strip(), "1.0.0")
        self.assertTrue((self.installed / "scripts" / "tool.py").is_file())
        backup = Path(result["backup"])
        self.assertEqual((backup / "VERSION").read_text(encoding="utf-8").strip(), "0.9.0")
        self.assertTrue((backup / "SKILL.md").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX symlink fixture")
    def test_cli_rejects_symlinked_installed_root(self):
        alias = self.base / "skills" / "alias"
        alias.symlink_to(self.installed, target_is_directory=True)
        package = self.package()
        with (
            mock.patch("sys.argv", ["update_skill.py", "apply", "--installed-root", str(alias)]),
            mock.patch("update_skill.fetch_latest_release", return_value=self.release),
            mock.patch("update_skill.download_package", return_value=package),
            mock.patch("builtins.print") as printed,
        ):
            result = main()
        self.assertEqual(result, 2)
        self.assertTrue(alias.is_symlink())
        self.assertEqual((self.installed / "VERSION").read_text(encoding="utf-8").strip(), "0.9.0")
        payload = json.loads(printed.call_args.args[0])
        self.assertFalse(payload["ok"])
        self.assertIn("不得是符号链接", payload["error"])

    def test_unsafe_package_does_not_replace_installation(self):
        before = (self.installed / "VERSION").read_bytes()
        with self.assertRaises(ValueError):
            apply_package(self.package(unsafe=True), self.installed, "v1.0.0")
        self.assertEqual((self.installed / "VERSION").read_bytes(), before)
        self.assertFalse((self.base / "escape.txt").exists())

    def test_missing_installer_does_not_replace_installation(self):
        with self.assertRaisesRegex(ValueError, "install_mcp.py"):
            apply_package(self.package(installer=False), self.installed, "1.0.0")
        self.assertEqual((self.installed / "VERSION").read_text().strip(), "0.9.0")

    def test_corrupt_script_falls_back_before_replacement(self):
        package = self.package()
        damaged = self.base / "damaged.skill"
        damaged.write_bytes(package.read_bytes().replace(b"print('ok')", b"print('xx')"))
        with (mock.patch("update_skill.registry_release", return_value=self.release),
              mock.patch("update_skill.download_package", return_value=package),
              mock.patch("update_skill.skill_from_artifact", side_effect=[damaged, package])):
            status = resolve_update(self.installed, "apply", self.base)
        self.assertEqual(status["source"], "npm")

    def test_version_mismatch_does_not_replace_installation(self):
        with self.assertRaises(ValueError):
            apply_package(self.package(version="9.9.9"), self.installed, "v1.0.0")
        self.assertEqual((self.installed / "VERSION").read_text(encoding="utf-8").strip(), "0.9.0")

    def startup(self):
        return StartupUpdate(self.base / "state", self.installed)

    def test_startup_activates_once_and_manual_check_bypasses_throttle(self):
        requirements = self.installed / "scripts/coordination/requirements.txt"
        requirements.parent.mkdir(parents=True)
        requirements.write_text("")
        package = self.package()

        def switch(candidate, install):
            self.assertEqual((self.installed / "VERSION").read_text().strip(), "0.9.0")
            candidate.active = install()

        activate = mock.Mock(side_effect=switch)
        with (mock.patch("update_skill.registry_release", return_value=self.release) as lookup,
              mock.patch("update_skill.download_package", return_value=package),
              mock.patch("update_skill.skill_from_artifact", return_value=package),
              mock.patch.object(Candidate, "start") as start):
            first = self.startup()
            first.run(activate)
            activate.assert_called_once()
            activate.call_args.args[0].close()
            self.assertEqual((self.installed / "VERSION").read_text().strip(), "1.0.0")
            self.assertEqual(json.loads(first.state.read_text())["status"], "updated")
            self.startup().run(activate)
            start.assert_called_once_with("1.0.0")
            lookup.assert_called_once()
            activate.assert_called_once()
            self.assertFalse(resolve_update(self.installed, "check", self.base)["update_available"])
            self.assertEqual(lookup.call_count, 2)

    def test_background_failure_is_throttled_and_keeps_installation(self):
        with (mock.patch("update_skill.registry_release", side_effect=OSError("offline")) as lookup,
              self.assertLogs("mcp", level="ERROR")):
            updater = self.startup()
            updater.run(self.fail)
            self.assertIn("未完成", updater.notice)
            self.startup().run(self.fail)
            self.assertEqual(lookup.call_count, 3)
        self.assertEqual((self.installed / "VERSION").read_text().strip(), "0.9.0")

    def test_source_and_opt_out_never_launch_a_check(self):
        root = self.base / ".agents/skills/lucid-workflow"
        with (mock.patch.object(threading.Thread, "start") as start,
              mock.patch.object(Path, "home", return_value=self.base),
              mock.patch("coordination.startup_update.default_state_directory", return_value=self.base),
              mock.patch.dict(os.environ, LUCID_WORKFLOW_NO_UPDATE="0")):
            StartupUpdate(self.base, SCRIPTS.parent).start(self.fail)
            StartupUpdate(self.base / "custom", root).start(self.fail)
            with mock.patch.dict(os.environ, LUCID_WORKFLOW_NO_UPDATE="1"):
                StartupUpdate(self.base, root).start(self.fail)
            start.assert_not_called()
            StartupUpdate(self.base, root).start(self.fail)
            start.assert_called_once()

    def test_only_completed_checks_are_throttled_for_ten_minutes(self):
        updater = self.startup()
        with (mock.patch("coordination.startup_update.time.time", return_value=1000) as clock,
              mock.patch("update_skill.registry_release", return_value=dict(self.release, version="0.9.0")) as lookup):
            updater._save("checking")
            updater.run(self.fail)
            clock.return_value = 1599
            self.startup().run(self.fail)
            lookup.assert_called_once()
            clock.return_value = 1600
            self.startup().run(self.fail)
            self.assertEqual(lookup.call_count, 2)
            self.assertEqual(json.loads(updater.state.read_text())["status"], "current")

    def test_wrong_candidate_version_or_pid_rejected_before_handoff(self):
        candidate = Candidate(self.base)
        self.addCleanup(candidate.close)
        (self.base / "endpoint.json").touch()
        process = mock.Mock(pid=123)
        process.poll.return_value = None
        candidate.process = process
        for pid, version in ((123, "0.9.0"), (456, "1.0.0")):
            endpoint = {"pid": pid, "service_version": version, "url": "http://127.0.0.1:1/mcp"}
            with (mock.patch("coordination.service_handoff.load_endpoint", return_value=endpoint),
                  self.assertRaisesRegex(ValueError, "版本不匹配")):
                asyncio.run(candidate._probe(self.base, "1.0.0"))

    def test_update_without_loadable_service_does_not_replace_running_installation(self):
        requirements = self.installed / "scripts/coordination/requirements.txt"
        requirements.parent.mkdir(parents=True)
        requirements.write_text("existing dependencies")
        updater = self.startup()
        activate = mock.Mock()
        info = inspect_update(self.installed, self.release)
        with (mock.patch("update_skill.prepare_update", return_value=(info, self.package())),
              mock.patch("coordination.install_mcp.ensure_dependencies") as sync,
              self.assertLogs("mcp", level="ERROR")):
            updater.run(activate)
        self.assertEqual(sync.call_count, 2)
        sync.assert_called_with(updater.state.parent, requirements)
        activate.assert_not_called()
        self.assertEqual(json.loads(updater.state.read_text())["status"], "error")
        self.assertEqual((self.installed / "VERSION").read_text().strip(), "0.9.0")


if __name__ == "__main__":
    unittest.main()
