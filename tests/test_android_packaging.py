from __future__ import annotations

import http.client
import importlib.util
import io
import shutil
import subprocess
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parent.parent
FETCH_SCRIPT = REPO_ROOT / "scripts" / "fetch_ghost_hid.py"


def _load_fetch_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("test_fetch_ghost_hid_module", FETCH_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load fetch_ghost_hid.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fake_archive(path: Path, *, malicious: bool = False) -> None:
    with zipfile.ZipFile(path, "w") as bundle:
        prefix = "ghost-hid-7d45b80/"
        bundle.writestr(prefix + "gradlew", "#!/bin/sh\necho gradle\n")
        bundle.writestr(prefix + "gradlew.bat", "@echo off\r\n")
        bundle.writestr(prefix + "app/build.gradle.kts", "// stub\n")
        bundle.writestr(prefix + "README.md", "upstream readme\n")
        if malicious:
            bundle.writestr("../escape.txt", "should not extract\n")


class TestAndroidSourceDistribution(unittest.TestCase):
    def test_ghost_hid_redirect_contains_only_readme(self) -> None:
        redirect = REPO_ROOT / "android" / "ghost-hid"
        self.assertTrue(redirect.is_dir())
        entries = sorted(path.name for path in redirect.iterdir())
        self.assertEqual(entries, ["README.md"])
        readme = (redirect / "README.md").read_text(encoding="utf-8")
        self.assertIn("https://github.com/ShubhamJ010/ghost-hid", readme)
        self.assertIn("ghost-hid-vinput.patch", readme)
        self.assertIn("MIT", readme)
        self.assertFalse((redirect / "app").exists())
        self.assertFalse((redirect / "gradlew").exists())

    def test_patch_and_build_scripts_reference_github_fetch(self) -> None:
        patch = (REPO_ROOT / "android" / "ghost-hid-vinput.patch").read_text(encoding="utf-8")
        self.assertIn("AmbientActivity.kt", patch)
        self.assertIn("HidDreamService.kt", patch)
        self.assertIn("android.service.dreams.DreamService", patch)
        self.assertIn("BurnInView", patch)
        self.assertIn("move_path", patch)
        self.assertIn("keepScreenAwake", patch)

        build_windows = (REPO_ROOT / "scripts" / "build_windows.ps1").read_text(encoding="utf-8")
        self.assertIn("fetch_ghost_hid.py", build_windows)
        self.assertIn(":app:assembleDebug", build_windows)
        self.assertIn("-SkipAndroid", build_windows)
        self.assertIn("ghost-hid-debug.apk", build_windows)

        build_sh = (REPO_ROOT / "scripts" / "build.sh").read_text(encoding="utf-8")
        self.assertIn("fetch_ghost_hid.py", build_sh)

        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertNotIn("android/ghost-hid/docs/images", gitignore)
        license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)

    def test_fetch_script_pins_github_commit_and_patch(self) -> None:
        module = _load_fetch_module()
        self.assertEqual(module.GHOST_HID_REPO_URL, "https://github.com/ShubhamJ010/ghost-hid")
        self.assertEqual(module.GHOST_HID_COMMIT, "7d45b80217274087afe85760fb0fc50560004d38")
        self.assertTrue(module.DEFAULT_PATCH.is_file())
        self.assertIn("android/ghost-hid-vinput.patch", str(module.DEFAULT_PATCH).replace("\\", "/"))

    def test_local_archive_extracts_applies_patch_and_uses_cache(self) -> None:
        if not (shutil.which("git") or shutil.which("patch")):
            self.skipTest("git/patch is required to test patch application")
        module = _load_fetch_module()
        with tempfile.TemporaryDirectory() as temp_name:
            temp = Path(temp_name)
            archive = temp / "ghost-hid.zip"
            _write_fake_archive(archive)
            patch = temp / "test.patch"
            patch.write_text(
                "diff --git a/vinput.txt b/vinput.txt\n"
                "new file mode 100644\n"
                "index 0000000..ce01363\n"
                "--- /dev/null\n"
                "+++ b/vinput.txt\n"
                "@@ -0,0 +1 @@\n"
                "+hello\n",
                encoding="utf-8",
            )
            dest = temp / "src"
            module.fetch_ghost_hid(
                dest,
                repo_url="https://example.invalid/ghost-hid",
                commit="7d45b80",
                patch_path=patch,
                archive_path=archive,
            )
            self.assertEqual((dest / "vinput.txt").read_text(encoding="utf-8"), "hello\n")
            self.assertTrue((dest / "gradlew.bat").is_file())
            self.assertTrue((dest / module.MARKER_NAME).is_file())

            # A cached checkout is not re-downloaded/re-extracted on the next call.
            (dest / "gradlew.bat").write_text("local edit\n", encoding="utf-8")
            module.fetch_ghost_hid(
                dest,
                repo_url="https://example.invalid/ghost-hid",
                commit="7d45b80",
                patch_path=patch,
                archive_path=archive,
            )
            self.assertEqual((dest / "gradlew.bat").read_text(encoding="utf-8"), "local edit\n")

            # --force replaces the cached tree and re-applies the patch.
            module.fetch_ghost_hid(
                dest,
                repo_url="https://example.invalid/ghost-hid",
                commit="7d45b80",
                patch_path=patch,
                archive_path=archive,
                force=True,
            )
            self.assertIn("@echo off", (dest / "gradlew.bat").read_text(encoding="utf-8"))
            self.assertEqual((dest / "vinput.txt").read_text(encoding="utf-8"), "hello\n")

    def test_git_apply_patch_applies_when_source_is_inside_outer_repository(self) -> None:
        git = shutil.which("git")
        if not git:
            self.skipTest("git is required to test nested-repository patch application")
        module = _load_fetch_module()
        with tempfile.TemporaryDirectory() as temp_name:
            temp = Path(temp_name)
            outer = temp / "outer"
            outer.mkdir()
            subprocess.run([git, "init", "-q"], cwd=outer, check=True, capture_output=True, text=True)
            archive = temp / "ghost-hid.zip"
            _write_fake_archive(archive)
            patch = temp / "test.patch"
            patch.write_text(
                "diff --git a/vinput.txt b/vinput.txt\n"
                "new file mode 100644\n"
                "index 0000000..ce01363\n"
                "--- /dev/null\n"
                "+++ b/vinput.txt\n"
                "@@ -0,0 +1 @@\n"
                "+hello\n",
                encoding="utf-8",
            )
            dest = outer / "build" / "src"
            module.fetch_ghost_hid(
                dest,
                repo_url="https://example.invalid/ghost-hid",
                commit="7d45b80",
                patch_path=patch,
                archive_path=archive,
            )
            self.assertEqual((dest / "vinput.txt").read_text(encoding="utf-8"), "hello\n")

    def test_archive_path_traversal_is_rejected(self) -> None:
        module = _load_fetch_module()
        with tempfile.TemporaryDirectory() as temp_name:
            temp = Path(temp_name)
            archive = temp / "bad.zip"
            _write_fake_archive(archive, malicious=True)
            with self.assertRaises(module.GhostHidFetchError):
                module.fetch_ghost_hid(
                    temp / "src",
                    repo_url="https://example.invalid/ghost-hid",
                    commit="7d45b80",
                    patch_path=None,
                    archive_path=archive,
                )
            self.assertFalse((temp / "escape.txt").exists())

    def test_download_retries_incomplete_read(self) -> None:
        module = _load_fetch_module()
        with tempfile.TemporaryDirectory() as temp_name:
            target = Path(temp_name) / "archive.zip"

            class BrokenResponse:
                def __enter__(self) -> "BrokenResponse":
                    return self

                def __exit__(self, *args: object) -> bool:
                    return False

                def read(self, size: int = -1) -> bytes:
                    raise http.client.IncompleteRead(b"partial")

            calls = iter([BrokenResponse(), io.BytesIO(b"downloaded zip")])
            with unittest.mock.patch.object(
                module.urllib.request,
                "urlopen",
                side_effect=lambda *args, **kwargs: next(calls),
            ) as mocked_urlopen, unittest.mock.patch.object(module.time, "sleep") as sleeper:
                module._download_archive("https://example.invalid/ghost-hid.zip", target)
            self.assertEqual(target.read_bytes(), b"downloaded zip")
            self.assertEqual(mocked_urlopen.call_count, 2)
            self.assertTrue(sleeper.called)


if __name__ == "__main__":
    unittest.main()
