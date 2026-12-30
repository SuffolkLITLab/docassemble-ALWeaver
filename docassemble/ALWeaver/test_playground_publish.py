# do not pre-load

import os
import subprocess
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml

from . import playground_publish
from .playground_publish import (
    _source_path_and_filename,
    find_project_github_sync,
    load_project_github_manifest,
    next_available_project_name,
    normalize_github_package_name,
    github_project_name,
    normalize_project_name,
    prepare_project_github_package,
    merge_github_snapshot,
)


class test_playground_publish(unittest.TestCase):
    def test_creation_license_follows_project_until_manifest_sets_one(self):
        for choice, expected in [
            ({}, "MIT License"),
            ({"license_choice": "MIT"}, "MIT License"),
            ({"license_choice": "All rights reserved"}, "All rights reserved"),
        ]:
            with self.subTest(choice=choice), tempfile.TemporaryDirectory() as root:

                class Area:
                    def __init__(self, uid, fix, section):
                        self.directory = os.path.join(root, section)

                    def finalize(self):
                        pass

                with patch.object(playground_publish, "create_saved_file", Area):
                    playground_publish.create_project(7, "Forms", **choice)
                    interview = Path(root, "playground", "Forms", "main.yml")
                    original = b'# keep this comment\nquestion: "Ready?"\n'
                    interview.write_bytes(original)
                    args = dict(
                        user_id=7, project_name="Forms", package_name="DifferentName"
                    )
                    preview = prepare_project_github_package(
                        **args, persist_manifest=False
                    )
                    self.assertEqual(preview["manifest"]["license"], expected)
                    saved = prepare_project_github_package(**args)
                    manifest = Path(saved["manifest_path"])
                    self.assertEqual(
                        yaml.safe_load(manifest.read_text())["license"], expected
                    )
                    manifest.write_text('license: "Apache-2.0"\n')
                    regenerated = prepare_project_github_package(**args)
                    self.assertEqual(regenerated["manifest"]["license"], "Apache-2.0")
                    self.assertEqual(interview.read_bytes(), original)

    def test_invalid_license_creates_no_files(self):
        with patch.object(playground_publish, "create_saved_file") as storage:
            with self.assertRaisesRegex(ValueError, "Choose MIT"):
                playground_publish.create_project(7, "Forms", license_choice="unknown")
            storage.assert_not_called()

    def test_github_project_name_follows_repository_and_branch(self):
        self.assertEqual(
            github_project_name("docassemble-ALWeaver", "main"), "ALWeaverMain"
        )
        self.assertEqual(
            github_project_name(
                "docassemble-MotionToStayEviction", "extra_code_fallback"
            ),
            "MotionToStayEvictionExtraCodeFallback",
        )
        self.assertEqual(github_project_name("Docassemble-forms", ""), "Forms")
        self.assertEqual(github_project_name("docassemble-Forms", "HEAD"), "Forms")
        self.assertEqual(
            github_project_name("docassemble-2024forms", "v1.2"), "P2024formsV12"
        )

    def test_merge_file_subprocess_failures_become_merge_conflicts(self):
        failures = (
            subprocess.TimeoutExpired(["git", "merge-file"], 30),
            OSError("git could not start"),
        )
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                with patch.object(
                    playground_publish.subprocess, "run", side_effect=failure
                ) as merge_file:
                    result = playground_publish._merge_file_content(
                        b"local\n", b"base\n", b"remote\n"
                    )

                self.assertIsNone(result)
                self.assertEqual(merge_file.call_args.kwargs["timeout"], 30)

    def test_github_pull_three_way_merges_non_overlapping_edits(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeArea:
                def __init__(self, section):
                    self.directory = str(root / section)
                    Path(self.directory).mkdir(parents=True, exist_ok=True)

                def finalize(self):
                    pass

            areas = {
                section: FakeArea(section)
                for section in playground_publish.PLAYGROUND_SECTIONS
            }
            project_dir = Path(areas["playground"].directory) / "Housing"
            project_dir.mkdir()
            base_text = "title: Original\nline2: same\nline3: same\nline4: same\nending: Original\n"
            local_text = base_text.replace("title: Original", "title: Local")
            remote_text = base_text.replace("ending: Original", "ending: Remote")
            (project_dir / "main.yml").write_text(local_text, encoding="utf-8")
            repo_path = "docassemble/HousingForms/data/questions/main.yml"
            sync = {
                "package": "HousingForms",
                "repository_url": "https://github.com/LegalAid/docassemble-HousingForms",
                "branch": "main",
            }
            with (
                patch.object(
                    playground_publish,
                    "create_saved_file",
                    side_effect=lambda _uid, fix, section: areas[section],
                ),
                patch.object(playground_publish, "prepare_project_github_package"),
                patch.object(
                    playground_publish, "record_project_github_sync"
                ) as record,
            ):
                result = merge_github_snapshot(
                    user_id=7,
                    project_name="Housing",
                    base_snapshot={"files": {repo_path: base_text.encode()}},
                    remote_snapshot={
                        "files": {repo_path: remote_text.encode()},
                        "branch": "main",
                        "sha": "remote-sha",
                    },
                    sync=sync,
                )

            merged = (project_dir / "main.yml").read_text(encoding="utf-8")
            self.assertTrue(result["merged"])
            self.assertIn("title: Local", merged)
            self.assertIn("ending: Remote", merged)
            record.assert_called_once()

    def test_github_pull_leaves_project_untouched_on_conflict(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeArea:
                def __init__(self, section):
                    self.directory = str(root / section)
                    Path(self.directory).mkdir(parents=True, exist_ok=True)

                def finalize(self):
                    pass

            areas = {
                section: FakeArea(section)
                for section in playground_publish.PLAYGROUND_SECTIONS
            }
            project_dir = Path(areas["playground"].directory) / "Housing"
            project_dir.mkdir()
            original = b"question: Local title\n"
            (project_dir / "main.yml").write_bytes(original)
            repo_path = "docassemble/HousingForms/data/questions/main.yml"
            with (
                patch.object(
                    playground_publish,
                    "create_saved_file",
                    side_effect=lambda _uid, fix, section: areas[section],
                ),
                patch.object(
                    playground_publish, "prepare_project_github_package"
                ) as prepare,
            ):
                result = merge_github_snapshot(
                    user_id=7,
                    project_name="Housing",
                    base_snapshot={"files": {repo_path: b"question: Base title\n"}},
                    remote_snapshot={
                        "files": {repo_path: b"question: Remote title\n"},
                        "branch": "main",
                        "sha": "remote-sha",
                    },
                    sync={
                        "package": "HousingForms",
                        "repository_url": "https://github.com/LegalAid/docassemble-HousingForms",
                        "branch": "main",
                    },
                )

            self.assertFalse(result["merged"])
            self.assertEqual((project_dir / "main.yml").read_bytes(), original)
            prepare.assert_not_called()

    def test_overwrite_pull_replaces_conflicts_and_removes_local_only_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeArea:
                def __init__(self, section):
                    self.directory = str(root / section)
                    Path(self.directory).mkdir(parents=True, exist_ok=True)

                def finalize(self):
                    pass

            areas = {
                section: FakeArea(section)
                for section in playground_publish.PLAYGROUND_SECTIONS
            }
            project_dir = Path(areas["playground"].directory) / "Housing"
            project_dir.mkdir()
            (project_dir / "main.yml").write_bytes(b"question: Local title\n")
            (project_dir / "local_only.yml").write_bytes(b"question: Local only\n")
            repo_path = "docassemble/HousingForms/data/questions/main.yml"
            remote_content = b"question: Remote title\n"
            with (
                patch.object(
                    playground_publish,
                    "create_saved_file",
                    side_effect=lambda _uid, fix, section: areas[section],
                ),
                patch.object(playground_publish, "prepare_project_github_package"),
                patch.object(
                    playground_publish, "record_project_github_sync"
                ) as record,
            ):
                result = merge_github_snapshot(
                    user_id=7,
                    project_name="Housing",
                    base_snapshot={"files": {repo_path: b"question: Base title\n"}},
                    remote_snapshot={
                        "files": {
                            repo_path: remote_content,
                            "docassemble/HousingForms/data/static/image.png": b"\x89PNG\x00remote",
                        },
                        "branch": "draft",
                        "sha": "remote-sha",
                    },
                    sync={
                        "package": "HousingForms",
                        "repository_url": "https://github.com/LegalAid/docassemble-HousingForms",
                    },
                    overwrite=True,
                )
            self.assertTrue(result["merged"])
            self.assertEqual((project_dir / "main.yml").read_bytes(), remote_content)
            self.assertFalse((project_dir / "local_only.yml").exists())
            self.assertEqual(
                (
                    Path(areas["playgroundstatic"].directory) / "Housing/image.png"
                ).read_bytes(),
                b"\x89PNG\x00remote",
            )
            self.assertEqual(record.call_args.kwargs["branch"], "draft")

    def test_normalize_project_name(self):
        self.assertEqual(normalize_project_name("My New Project"), "MyNewProject")
        self.assertEqual(
            normalize_project_name("123 starts with digits"), "P123startswithdigits"
        )
        self.assertEqual(normalize_project_name("default"), "defaultProject")
        self.assertEqual(normalize_project_name("!!!"), "ALWeaverProject")

    def test_next_available_project_name_when_unused(self):
        self.assertEqual(
            next_available_project_name(
                "HousingCase", ["OtherProject", "HousingCase2"]
            ),
            "HousingCase",
        )

    def test_next_available_project_name_increments_suffix(self):
        self.assertEqual(
            next_available_project_name(
                "HousingCase", ["HousingCase", "HousingCase1", "HousingCase2"]
            ),
            "HousingCase3",
        )
        self.assertEqual(
            next_available_project_name(
                "HousingCase9", ["HousingCase9", "HousingCase10"]
            ),
            "HousingCase11",
        )

    def test_source_filename_adds_extension_when_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "next_steps.docx"
            source_path.write_bytes(b"test")

            class DummyFile:
                filename = "hello_planet2__copy_next_steps"

                def path(self):
                    return str(source_path)

            resolved_path, resolved_name = _source_path_and_filename(DummyFile())
            self.assertEqual(resolved_path, str(source_path))
            self.assertEqual(resolved_name, "hello_planet2__copy_next_steps.docx")

    def test_normalize_github_package_name_accepts_docassemble_prefix(self):
        self.assertEqual(
            normalize_github_package_name("docassemble-HousingForms"),
            "HousingForms",
        )
        with self.assertRaises(ValueError):
            normalize_github_package_name("housing-forms")

    def test_record_github_sync_normalizes_fallback_commit_filename(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir) / "Housing"
            project_dir.mkdir()
            manifest_path = project_dir / "docassemble.HousingForms"
            manifest_path.write_text("dependencies: []\n", encoding="utf-8")

            class FakeArea:
                directory = temp_dir

                def finalize(self):
                    pass

            with patch.object(
                playground_publish,
                "create_saved_file",
                return_value=FakeArea(),
            ):
                playground_publish.record_project_github_sync(
                    user_id=7,
                    project_name="Housing",
                    package_name="docassemble-HousingForms",
                    repository_url=(
                        "https://github.com/LegalAid/docassemble-HousingForms"
                    ),
                    branch="main",
                    commit_sha="abc123",
                )

            self.assertEqual(
                (project_dir / ".docassemble-HousingForms").read_text(encoding="utf-8"),
                "abc123\n",
            )
            self.assertFalse(
                (project_dir / ".docassemble-docassemble-HousingForms").exists()
            )

    def test_record_github_sync_persists_to_cloud_before_reopening(self):
        """A fresh SavedFile.fix() restores cloud state over unsaved writes."""
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir) / "Housing"
            project_dir.mkdir()
            cloud = {"docassemble.HousingForms": "dependencies: []\n"}

            class CloudArea:
                directory = temp_dir

                def __init__(self, _uid, *, fix, section):
                    for path in project_dir.iterdir():
                        path.unlink()
                    for name, content in cloud.items():
                        (project_dir / name).write_text(content, encoding="utf-8")

                def finalize(self):
                    cloud.clear()
                    cloud.update(
                        (path.name, path.read_text(encoding="utf-8"))
                        for path in project_dir.iterdir()
                    )

            with patch.object(playground_publish, "create_saved_file", CloudArea):
                for owner, branch, commit in (
                    ("Personal", "main", "a" * 40),
                    ("LegalAid", "release/forms", "b" * 40),
                ):
                    url = f"https://github.com/{owner}/docassemble-HousingForms"
                    playground_publish.record_project_github_sync(
                        user_id=7,
                        project_name="Housing",
                        package_name="HousingForms",
                        repository_url=url,
                        branch=branch,
                        commit_sha=commit,
                    )
                    # A later request/worker loads only what was uploaded.
                    sync = find_project_github_sync(user_id=7, project_name="Housing")
                    self.assertEqual(sync["repository_url"], url)
                    self.assertEqual(sync["branch"], branch)
                    self.assertEqual(sync["commit"], commit)
                    self.assertEqual(cloud[".docassemble-HousingForms"], commit + "\n")

    def test_sync_order_survives_storage_timestamp_changes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir) / "Housing"
            project_dir.mkdir()

            class FakeArea:
                directory = temp_dir

                def finalize(self):
                    pass

            with patch.object(
                playground_publish, "create_saved_file", return_value=FakeArea()
            ):
                for package, synced_at in (("Old", 100), ("Latest", 200)):
                    (project_dir / f"docassemble.{package}").write_text(
                        "dependencies: []\n", encoding="utf-8"
                    )
                    with patch.object(
                        playground_publish.time, "time", return_value=synced_at
                    ):
                        playground_publish.record_project_github_sync(
                            user_id=7,
                            project_name="Housing",
                            package_name=package,
                            repository_url=f"https://github.com/LegalAid/docassemble-{package}",
                            branch="main",
                            commit_sha="a" * 40,
                        )
                # Downloading/editing an older package must not select it.
                for path in project_dir.iterdir():
                    stamp = 900 if "Old" in path.name else 300
                    os.utime(path, (stamp, stamp))
                sync = find_project_github_sync(user_id=7, project_name="Housing")
                self.assertEqual(sync["package"], "Latest")

    def test_edited_legacy_manifest_does_not_replace_a_reliable_sync(self):
        for use_stamp in (True, False):
            with (
                self.subTest(use_stamp=use_stamp),
                tempfile.TemporaryDirectory() as temp_dir,
            ):
                project_dir = Path(temp_dir) / "Housing"
                project_dir.mkdir()
                for package, stamp in (("Legacy", 900), ("Latest", 200)):
                    manifest = {
                        "github_url": f"https://github.com/LegalAid/docassemble-{package}",
                        "github_branch": "main",
                        "github_commit": "a" * 40,
                    }
                    if package == "Latest" and use_stamp:
                        manifest["weaver_github_synced_at"] = 200
                    path = project_dir / f"docassemble.{package}"
                    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
                    os.utime(path, (stamp, stamp))
                if not use_stamp:
                    # Native records still compete by their commit marker time.
                    marker = project_dir / ".docassemble-Latest"
                    marker.write_text("a" * 40 + "\n", encoding="utf-8")
                    os.utime(marker, (200, 200))

                class FakeArea:
                    directory = temp_dir

                with patch.object(
                    playground_publish, "create_saved_file", return_value=FakeArea()
                ):
                    sync = find_project_github_sync(user_id=7, project_name="Housing")
                self.assertEqual(sync["package"], "Latest")

    def test_failed_retarget_preserves_docassembles_last_published_target(self):
        old_url = "https://github.com/OldOrg/docassemble-HousingForms"
        new_url = "https://github.com/NewOrg/docassemble-HousingForms"
        old_commit = "a" * 40
        new_commit = "b" * 40
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeArea:
                def __init__(self, section):
                    self.directory = str(root / section)
                    Path(self.directory).mkdir(parents=True, exist_ok=True)

                def finalize(self):
                    pass

            areas = {
                section: FakeArea(section)
                for section in playground_publish.PLAYGROUND_SECTIONS
            }
            questions_dir = Path(areas["playground"].directory) / "Housing"
            questions_dir.mkdir()
            (questions_dir / "main.yml").write_text(
                "question: Housing\n", encoding="utf-8"
            )
            packages_dir = Path(areas["playgroundpackages"].directory) / "Housing"
            packages_dir.mkdir()
            manifest_path = packages_dir / "docassemble.HousingForms"
            manifest_path.write_text(
                f"github_url: {old_url}\n"
                "github_branch: release/old\n"
                f"github_commit: {old_commit}\n",
                encoding="utf-8",
            )
            commit_file = packages_dir / ".docassemble-HousingForms"
            commit_file.write_text(old_commit + "\n", encoding="utf-8")

            with patch.object(
                playground_publish,
                "create_saved_file",
                side_effect=lambda _uid, fix, section: areas[section],
            ):
                # The publish request prepares files but fails before the
                # worker records a successful commit to the new owner.
                prepare_project_github_package(
                    user_id=7,
                    project_name="Housing",
                    package_name="HousingForms",
                )
                after_failure = playground_publish.find_project_github_sync(
                    user_id=7, project_name="Housing"
                )
                self.assertEqual(after_failure["repository_url"], old_url)
                self.assertEqual(after_failure["branch"], "release/old")
                self.assertEqual(after_failure["commit"], old_commit)
                self.assertEqual(
                    commit_file.read_text(encoding="utf-8"), old_commit + "\n"
                )

                # A successful publish replaces Docassemble's target and marker.
                playground_publish.record_project_github_sync(
                    user_id=7,
                    project_name="Housing",
                    package_name="HousingForms",
                    repository_url=new_url,
                    branch="release/new",
                    commit_sha=new_commit,
                )
                after_success = playground_publish.find_project_github_sync(
                    user_id=7, project_name="Housing"
                )
                self.assertEqual(after_success["repository_url"], new_url)
                self.assertEqual(after_success["branch"], "release/new")
                self.assertEqual(after_success["commit"], new_commit)

    def test_find_github_sync_prefers_the_last_published_package(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            project_dir = Path(temp_dir) / "Housing"
            project_dir.mkdir()
            for package, stamp, commit in (
                ("Alpha", 100, "a" * 40),
                ("Zeta", 200, "b" * 40),
                ("Draft", 300, ""),
            ):
                manifest = project_dir / f"docassemble.{package}"
                manifest.write_text(
                    f"github_url: https://github.com/LegalAid/docassemble-{package}\n"
                    "github_branch: feature/housing\n"
                    f"github_commit: {commit}\n",
                    encoding="utf-8",
                )
                os.utime(manifest, (stamp, stamp))
                if commit:
                    commit_file = project_dir / f".docassemble-{package}"
                    commit_file.write_text(commit + "\n", encoding="utf-8")
                    os.utime(commit_file, (stamp, stamp))

            class FakeArea:
                directory = temp_dir

            with patch.object(
                playground_publish,
                "create_saved_file",
                return_value=FakeArea(),
            ):
                sync = find_project_github_sync(user_id=7, project_name="Housing")

            self.assertIsNotNone(sync)
            self.assertEqual(sync["package"], "Zeta")
            self.assertEqual(sync["branch"], "feature/housing")

    def test_snapshot_project_files_rejects_nested_data_files(self):
        with self.assertRaisesRegex(ValueError, "nested files"):
            playground_publish._snapshot_project_files(
                {
                    "docassemble/HousingForms/data/questions/main.yml": b"question: Hi\n",
                    "docassemble/HousingForms/data/static/images/logo.svg": b"<svg />",
                }
            )

    def test_prepare_project_github_package_lists_every_visible_project_file(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)

            class FakeArea:
                def __init__(self, section):
                    self.directory = str(root / section)
                    Path(self.directory).mkdir(parents=True, exist_ok=True)
                    self.finalized = False

                def finalize(self):
                    self.finalized = True

            areas = {
                section: FakeArea(section)
                for section in (
                    "playground",
                    "playgroundtemplate",
                    "playgroundmodules",
                    "playgroundstatic",
                    "playgroundsources",
                    "playgroundpackages",
                )
            }
            for section, filename in (
                ("playground", "main.yml"),
                ("playgroundtemplate", "form.docx"),
                ("playgroundmodules", "helpers.py"),
                ("playgroundstatic", "logo.svg"),
                ("playgroundsources", "terms.yml"),
            ):
                project_dir = Path(areas[section].directory) / "Housing"
                project_dir.mkdir(parents=True, exist_ok=True)
                (project_dir / filename).write_text("test", encoding="utf-8")
                (project_dir / ".placeholder").write_text("", encoding="utf-8")

            with patch.object(
                playground_publish,
                "create_saved_file",
                side_effect=lambda _uid, fix, section: areas[section],
            ):
                result = prepare_project_github_package(
                    user_id=7,
                    project_name="Housing",
                    package_name="HousingForms",
                    author_name="Ada Developer",
                    author_email="ada@example.com",
                    github_url="https://github.com/LegalAid/docassemble-HousingForms",
                )

            manifest = yaml.safe_load(Path(result["manifest_path"]).read_text())
            self.assertEqual(result["repository"], "docassemble-HousingForms")
            self.assertEqual(manifest["interview_files"], ["main.yml"])
            self.assertEqual(manifest["template_files"], ["form.docx"])
            self.assertEqual(manifest["module_files"], ["helpers.py"])
            self.assertEqual(manifest["static_files"], ["logo.svg"])
            self.assertEqual(manifest["sources_files"], ["terms.yml"])
            self.assertEqual(manifest["author_email"], "ada@example.com")
            self.assertEqual(
                manifest["github_url"],
                "https://github.com/LegalAid/docassemble-HousingForms",
            )
            self.assertNotIn(".placeholder", str(manifest))
            self.assertTrue(areas["playgroundpackages"].finalized)

            # A download refreshes all file lists without changing the saved
            # package manifest, and also works before an interview is created.
            original_manifest = Path(result["manifest_path"]).read_bytes()
            (root / "playground" / "Housing" / "main.yml").unlink()
            (root / "playgroundtemplate" / "Housing" / "extra.pdf").write_bytes(b"pdf")
            areas["playgroundpackages"].finalized = False
            with patch.object(
                playground_publish,
                "create_saved_file",
                side_effect=lambda _uid, fix, section: areas[section],
            ):
                download = prepare_project_github_package(
                    user_id=7,
                    project_name="Housing",
                    package_name="HousingForms",
                    persist_manifest=False,
                    require_interview=False,
                )
            self.assertEqual(download["manifest"]["interview_files"], [])
            self.assertEqual(
                download["manifest"]["template_files"], ["extra.pdf", "form.docx"]
            )
            self.assertEqual(
                Path(result["manifest_path"]).read_bytes(), original_manifest
            )
            self.assertFalse(areas["playgroundpackages"].finalized)

            # The publishing worker reads the manifest back through the saved
            # file area, which may be a different host than wrote it.
            fetched = []

            def fake_create_saved_file(_uid, fix, section):
                fetched.append((section, fix))
                return areas[section]

            with patch.object(
                playground_publish,
                "create_saved_file",
                side_effect=fake_create_saved_file,
            ):
                loaded, loaded_path = load_project_github_manifest(
                    user_id=7,
                    project_name="Housing",
                    package_name="HousingForms",
                )

            self.assertEqual(loaded_path, result["manifest_path"])
            self.assertEqual(loaded, manifest)
            self.assertEqual(fetched, [("playgroundpackages", True)])

    def test_load_project_github_manifest_reports_a_missing_manifest(self):
        with tempfile.TemporaryDirectory() as temp_dir:

            class FakeArea:
                directory = temp_dir

            with patch.object(
                playground_publish,
                "create_saved_file",
                return_value=FakeArea(),
            ):
                with self.assertRaises(ValueError) as raised:
                    load_project_github_manifest(
                        user_id=7,
                        project_name="Housing",
                        package_name="HousingForms",
                    )

        self.assertIn("prepare the project again", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
