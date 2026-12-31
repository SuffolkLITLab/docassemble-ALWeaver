# do not pre-load

from contextlib import contextmanager, nullcontext
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tarfile
import types
import unittest
import zipfile
from unittest.mock import patch

from flask import Flask, session
from jinja2 import DebugUndefined

from . import docassemble_compat


class TestDocassembleCompatibilityInterface(unittest.TestCase):
    def setUp(self):
        self.calls = []
        calls = self.calls

        class FakeFunctions:
            server = types.SimpleNamespace()
            # Stands in for a server whose startup already imported every
            # package, so the custom datatype fallback stays out of the way.
            custom_types = {"fake_datatype": {}}

            @staticmethod
            def create_session(yaml_filename, secret=None, url_args=None):
                calls.append(("create", yaml_filename, secret, url_args))
                return "session-123"

            @staticmethod
            def get_session_variables(*args, **kwargs):
                calls.append(("variables", args, kwargs))
                return {"answer": 42}

            @staticmethod
            def set_session_variables(*args, **kwargs):
                calls.append(("set", args, kwargs))

            @staticmethod
            def get_question_data(*args, **kwargs):
                calls.append(("question", args, kwargs))
                return {"questionName": "intro"}

            @staticmethod
            def go_back_in_session(*args, **kwargs):
                calls.append(("back", args, kwargs))
                return "back"

            @staticmethod
            def run_action_in_session(*args, **kwargs):
                calls.append(("action", args, kwargs))
                return True

        self.functions = FakeFunctions()
        self.functions.server.run_action_in_session = lambda **kwargs: {
            "status": "success",
            "data": {"observed": kwargs["action"]},
            "warnings": ["test warning"],
        }
        self.base_patch = patch.object(
            docassemble_compat, "_base_functions", return_value=self.functions
        )
        self.hook_patch = patch.object(
            docassemble_compat, "_pluggy_action_hook", return_value=None
        )
        self.base_patch.start()
        self.hook_patch.start()

    def tearDown(self):
        self.hook_patch.stop()
        self.base_patch.stop()

    def test_target_session_wrappers_use_stable_high_level_functions(self):
        target = docassemble_compat.create_target_session(
            "pkg:interview.yml", secret="secret", url_args={"test": "1"}
        )
        self.assertEqual(target.session_id, "session-123")
        self.assertEqual(
            docassemble_compat.get_target_variables(target), {"answer": 42}
        )
        docassemble_compat.set_target_variables(
            target,
            {"seeded": True},
            delete=["old"],
            overwrite=True,
            process_objects=True,
        )
        self.assertEqual(
            docassemble_compat.get_target_question(target)["questionName"], "intro"
        )
        self.assertEqual(docassemble_compat.go_back_target_session(target), "back")
        docassemble_compat.run_target_action(target, "inspect", read_only=True)

        set_call = next(call for call in self.calls if call[0] == "set")
        self.assertEqual(set_call[2]["delete"], ["old"])
        self.assertTrue(set_call[2]["overwrite"])
        action_call = next(call for call in self.calls if call[0] == "action")
        self.assertTrue(action_call[2]["read_only"])

    def test_debug_cleanup_uses_normal_deletion_and_releases_lock_on_failure(self):
        from unittest.mock import Mock

        delete = Mock()
        lock = Mock()
        unlock = Mock()
        values = {
            "user_interviews": delete,
            "obtain_lock": lock,
            "release_lock": unlock,
        }
        target = docassemble_compat.TargetSession(
            "docassemble.playground7:main.yml", "owned-debug-id"
        )
        with patch.object(
            docassemble_compat,
            "_first_webapp_attr",
            side_effect=lambda candidates, purpose: values[candidates[0][1]],
        ):
            docassemble_compat.delete_target_session(target, 7)
            delete.assert_called_once_with(
                action="delete",
                filename=target.yaml_filename,
                session=target.session_id,
                user_id=7,
                delete_shared=True,
                admin=True,
            )
            lock.assert_called_once_with(target.session_id, target.yaml_filename)
            unlock.assert_called_once_with(target.session_id, target.yaml_filename)
            unlock.reset_mock()
            delete.side_effect = RuntimeError("database unavailable")
            with self.assertRaises(RuntimeError):
                docassemble_compat.delete_target_session(target, 7)
            unlock.assert_called_once_with(target.session_id, target.yaml_filename)

    def test_19_worker_cleanup_deletes_without_importing_interview_server(self):
        from unittest.mock import Mock

        redis = Mock()
        redis.get.return_value = None
        reset_user_dict = Mock(side_effect=lambda *args, **kwargs: redis.locked())
        target = docassemble_compat.TargetSession(
            "docassemble.playground7:main.yml", "owned-debug-id"
        )
        modules = {
            "docassemble.webapp.backend": types.SimpleNamespace(
                reset_user_dict=reset_user_dict
            ),
            "docassemble.webapp.daredis": types.SimpleNamespace(r=redis),
        }
        searched = []

        def missing_110_helpers(candidates, purpose):
            searched.extend(module for module, _attribute in candidates)
            raise docassemble_compat.DocassembleCompatibilityError(purpose)

        saved_server = sys.modules.pop("docassemble.webapp.server", None)
        try:
            with (
                patch.dict(sys.modules, modules),
                patch.object(
                    docassemble_compat,
                    "_first_webapp_attr",
                    side_effect=missing_110_helpers,
                ),
            ):
                docassemble_compat.delete_target_session(target, 7)
        finally:
            if saved_server is not None:
                sys.modules["docassemble.webapp.server"] = saved_server

        self.assertNotIn("docassemble.webapp.server", searched)
        self.assertNotIn("docassemble.webapp.server", sys.modules)
        lock_key = "da:lock:owned-debug-id:docassemble.playground7:main.yml"
        redis.set.assert_called_once_with(lock_key, 1, ex=4)
        redis.pipeline.return_value.expire.assert_any_call(
            "da:session:uid:owned-debug-id:i:docassemble.playground7:main.yml"
            ":userid:7",
            12,
        )
        reset_user_dict.assert_called_once_with(
            target.session_id, target.yaml_filename, user_id=7, force=True
        )
        # Deletion happens while holding Docassemble's interview lock.
        self.assertEqual(
            [
                name
                for name, _args, _kwargs in redis.mock_calls
                if name in ("set", "locked", "delete")
            ],
            ["set", "locked", "delete"],
        )
        redis.delete.assert_called_once_with(lock_key)

    def test_progress_revision_is_scoped_to_exact_session_without_reading_answers(self):
        import datetime
        from sqlalchemy import (
            create_engine,
            MetaData,
            Table,
            Column,
            Integer,
            String,
            DateTime,
        )

        engine = create_engine("sqlite://")
        metadata = MetaData()
        table = Table(
            "history",
            metadata,
            Column("indexno", Integer, primary_key=True),
            Column("key", String),
            Column("filename", String),
            Column("modtime", DateTime),
        )
        metadata.create_all(engine)
        now = datetime.datetime.now()
        target = docassemble_compat.TargetSession(
            "docassemble.playground7:main.yml", "owned-debug-id"
        )
        with engine.begin() as connection:
            connection.execute(
                table.insert(),
                [
                    {
                        "indexno": 1,
                        "key": target.session_id,
                        "filename": target.yaml_filename,
                        "modtime": now,
                    },
                    {
                        "indexno": 2,
                        "key": target.session_id,
                        "filename": target.yaml_filename,
                        "modtime": now,
                    },
                    {
                        "indexno": 99,
                        "key": "another-session",
                        "filename": target.yaml_filename,
                        "modtime": now,
                    },
                ],
            )
            db = types.SimpleNamespace(session=connection)
            with patch.object(
                docassemble_compat, "_first_webapp_attr", side_effect=[db, table.c]
            ):
                self.assertEqual(
                    docassemble_compat.get_target_session_revision(target), (2, now)
                )
            with patch.object(
                docassemble_compat, "_first_webapp_attr", side_effect=[db, table.c]
            ):
                self.assertIsNone(
                    docassemble_compat.get_target_session_revision(
                        docassemble_compat.TargetSession(
                            target.yaml_filename, "missing"
                        )
                    )
                )

    def test_raw_action_normalizes_19_server_and_prefers_110_hook(self):
        target = docassemble_compat.TargetSession("pkg:interview.yml", "session-123")
        result = docassemble_compat.run_target_action_raw(
            target, "al_weaver.inspect_object"
        )

        self.assertEqual(result.status, "success")
        self.assertEqual(result.data, {"observed": "al_weaver.inspect_object"})
        self.assertEqual(result.warnings, ["test warning"])

        captured = {}

        def hook(**kwargs):
            captured.update(kwargs)
            return {"status": "success", "data": {"hook": True}}

        target = docassemble_compat.TargetSession("pkg:interview.yml", "session-123")
        with patch.object(docassemble_compat, "_pluggy_action_hook", return_value=hook):
            result = docassemble_compat.run_target_action_raw(target, "inspect")

        self.assertEqual(result.data, {"hook": True})
        self.assertTrue(captured["read_only"])

    def test_every_target_session_call_gets_the_runtime_thread_context(self):
        """Actions need the same thread context the other wrappers install.

        Without it Docassemble runs an allowlisted ``al_weaver.inspect_*``
        action with no ``current_info`` and no guarantee that custom datatypes
        are registered, unlike the identical question and variable reads.
        """
        entered = []
        target = docassemble_compat.TargetSession("pkg:interview.yml", "session-123")

        @contextmanager
        def counting_context():
            entered.append(True)
            yield

        with patch.object(docassemble_compat, "_runtime_context", counting_context):
            docassemble_compat.run_target_action(target, "inspect")
            docassemble_compat.run_target_action_raw(target, "inspect")

        self.assertEqual(len(entered), 2)

    def test_custom_datatype_discovery_is_skipped_when_docassemble_loaded_them(self):
        """Docassemble's own startup import is what normally registers these.

        Repeating its filesystem walk on a server that already has custom
        datatypes would read every installed package on the first debugger
        click for nothing.
        """
        self.functions.custom_types = {"al_phone": object()}
        with (
            patch.object(docassemble_compat, "_CUSTOM_DATATYPES_LOADED", False),
            patch.object(docassemble_compat, "_import_custom_datatype_modules") as scan,
        ):
            docassemble_compat._load_custom_datatypes()
            self.assertFalse(scan.called)

        self.functions.custom_types = {}
        with (
            patch.object(docassemble_compat, "_CUSTOM_DATATYPES_LOADED", False),
            patch.object(docassemble_compat, "_import_custom_datatype_modules") as scan,
        ):
            docassemble_compat._load_custom_datatypes()
            docassemble_compat._load_custom_datatypes()
            self.assertEqual(scan.call_count, 1)

    def test_docx_jinja_environment_uses_installed_docassemble_layout(self):
        environment = docassemble_compat.create_docx_jinja_environment(
            undefined=DebugUndefined
        )

        self.assertIs(environment.undefined, DebugUndefined)
        self.assertIn("ampersand_filter", environment.filters)


class TestWebappAccessors(unittest.TestCase):
    """The webapp internals the Weaver needs moved between 1.9.x and 1.10.x."""

    LAYOUT_19 = {
        "docassemble.webapp.app_object": {"app": "flask-app", "csrf": "csrf"},
        "docassemble.webapp.daredis": {"r": "redis"},
        "docassemble.webapp.server": {"r": "redis", "api_verify": "api-verify"},
        "docassemble.webapp.worker_common": {
            "workerapp": "worker",
            "bg_context": nullcontext,
        },
    }
    LAYOUT_110 = {
        "docassemble.webapp.app_object": {"flaskapp": "flask-app"},
        "docassemble.webapp.extensions": {"csrf": "csrf"},
        "docassemble.webapp.daredis": {"r": "redis"},
        "docassemble.webapp.api.helpers": {"api_verify": "api-verify"},
        "docassemble.webapp.worker_common": {"workerapp": "worker"},
        "docassemble.webapp.tasks.context": {"bg_context": nullcontext},
    }

    @contextmanager
    def _layout(self, modules):
        """Present exactly one Docassemble layout, with nothing else installed."""
        stubs = {}
        for module_name, attributes in modules.items():
            module = types.ModuleType(module_name)
            for name, value in attributes.items():
                setattr(module, name, value)
            stubs[module_name] = module
        removed = {
            name: module
            for name, module in sys.modules.items()
            if name.startswith("docassemble.webapp") and name not in stubs
        }
        for name in removed:
            del sys.modules[name]

        def unavailable_import(module_name):
            raise ImportError(f"{module_name} is not installed")

        isolated_importlib = types.SimpleNamespace(import_module=unavailable_import)
        try:
            with patch.dict(sys.modules, stubs, clear=False):
                with patch.object(docassemble_compat, "importlib", isolated_importlib):
                    yield
        finally:
            sys.modules.update(removed)

    def test_project_zip_supports_both_layouts_and_returns_rewound_archive(self):
        for module in (
            "docassemble.webapp.files",
            "docassemble.webapp.files.savedfile",
        ):
            with self.subTest(module=module):
                archive = io.BytesIO(b"native zip bytes")
                archive.seek(0, 2)  # The native writer leaves its cursor at EOF.
                calls = []

                def builder(package, info, author, timezone, current_project="default"):
                    calls.append((package, info, author, timezone, current_project))
                    return archive

                with self._layout({module: {"make_package_zip": builder}}):
                    result = docassemble_compat.build_project_zip(
                        package="Housing",
                        project="HousingBranch",
                        user_id=12,
                        package_info={"interview_files": ["main.yml", "extra.yml"]},
                        author_name="Author",
                        author_email="author@example.org",
                    )
                # Returned open so the route can stream it, not read into memory.
                self.assertIs(result, archive)
                self.assertFalse(archive.closed)
                self.assertEqual(result.read(), b"native zip bytes")
                self.assertEqual(calls[0][0], "Housing")
                self.assertEqual(
                    calls[0][1]["interview_files"], ["main.yml", "extra.yml"]
                )
                self.assertEqual(calls[0][2]["id"], 12)
                self.assertEqual(calls[0][3:], ("UTC", "HousingBranch"))

    def test_project_zip_closes_native_archive_when_rewind_fails(self):
        class BrokenArchive(io.BytesIO):
            def seek(self, *args):
                raise OSError("bad seek")

        archive = BrokenArchive(b"zip")
        builder = lambda *args, **kwargs: archive
        with self._layout({"docassemble.webapp.files": {"make_package_zip": builder}}):
            with self.assertRaises(OSError):
                docassemble_compat.build_project_zip(
                    package="Housing",
                    project="HousingBranch",
                    user_id=12,
                    package_info={},
                    author_name="Author",
                    author_email="author@example.org",
                )
        self.assertTrue(archive.closed)

    def _resolve_all(self):
        return {
            "app": docassemble_compat.get_flask_app(),
            "csrf": docassemble_compat.get_csrf(),
            "redis": docassemble_compat.get_redis_client(),
            "api_verify": docassemble_compat.get_api_verify(),
            "worker": docassemble_compat.get_worker_app(),
        }

    def test_accessors_resolve_against_both_docassemble_layouts(self):
        expected = {
            "app": "flask-app",
            "csrf": "csrf",
            "redis": "redis",
            "api_verify": "api-verify",
            "worker": "worker",
        }
        for label, layout in (("1.9.x", self.LAYOUT_19), ("1.10.x", self.LAYOUT_110)):
            with self.subTest(layout=label):
                with self._layout(layout):
                    self.assertEqual(self._resolve_all(), expected)

    def test_background_context_is_found_in_both_layouts(self):
        for label, layout in (("1.9.x", self.LAYOUT_19), ("1.10.x", self.LAYOUT_110)):
            with self.subTest(layout=label):
                with self._layout(layout):
                    with docassemble_compat.background_context():
                        pass

    def test_missing_capability_raises_compatibility_error(self):
        with self._layout({}):
            with self.assertRaises(docassemble_compat.DocassembleCompatibilityError):
                docassemble_compat.get_flask_app()

    def test_already_imported_modules_are_preferred_over_new_imports(self):
        """Probing must never import a webapp module the process is not using."""
        stub = types.ModuleType("docassemble.webapp.server")
        stub.r = "redis-from-loaded-module"
        with patch.dict(sys.modules, {"docassemble.webapp.server": stub}, clear=False):
            imported = []

            def record(module_name):
                imported.append(module_name)
                raise ImportError(module_name)

            with patch.object(
                docassemble_compat.importlib, "import_module", side_effect=record
            ):
                self.assertEqual(
                    docassemble_compat._first_webapp_attr(
                        (
                            ("docassemble.webapp.daredis", "r"),
                            ("docassemble.webapp.server", "r"),
                        ),
                        "its Redis client",
                    ),
                    "redis-from-loaded-module",
                )
            self.assertEqual(imported, [])

    def test_initialize_interview_context_falls_back_to_19x_locations(self):
        """1.9.x has neither ``docassemble.base.thread_context`` nor
        ``docassemble.webapp.utils.helpers`` — confirmed against the real
        upstream source at v1.9.13 in
        ``test_19_and_110_session_contracts_when_checkout_available``. On
        1.9.x, ``this_thread`` lives on ``docassemble.base.functions`` and
        ``current_info`` lives on ``docassemble.webapp.server``. Without this
        fallback ``this_thread.current_info`` is silently never populated on
        a 1.9.x server, and Docassemble's own session creation (which reads
        ``this_thread.current_info['user']['device_id']`` unconditionally)
        breaks in ways that surface as unrelated-looking interview errors.
        """
        functions_stub = types.ModuleType("docassemble.base.functions")
        this_thread = types.SimpleNamespace()
        functions_stub.this_thread = this_thread

        captured = {}

        def fake_current_info(**kwargs):
            captured.update(kwargs)
            return {"user": {"device_id": kwargs["device_id"]}}

        layout = dict(self.LAYOUT_19)
        layout["docassemble.webapp.server"] = dict(layout["docassemble.webapp.server"])
        layout["docassemble.webapp.server"]["current_info"] = fake_current_info

        flask_login_stub = types.ModuleType("flask_login")
        flask_login_stub.current_user = types.SimpleNamespace(id=7)
        app = Flask(__name__)
        with patch.dict(
            sys.modules, {"docassemble.base.thread_context": None}, clear=False
        ):
            with self._layout(layout):
                with patch.dict(
                    sys.modules,
                    {"docassemble.base.functions": functions_stub},
                    clear=False,
                ):
                    with patch.dict(
                        sys.modules, {"flask_login": flask_login_stub}, clear=False
                    ):
                        with app.test_request_context("/"):
                            docassemble_compat.initialize_interview_context()

        self.assertEqual(
            this_thread.current_info, {"user": {"device_id": "alweaver-runtime"}}
        )
        self.assertEqual(captured["session_uid"], "7")

    def test_runtime_context_degrades_when_thread_context_is_missing(self):
        """``_runtime_context`` must not require the 1.10.x-only module."""
        with patch.dict(
            sys.modules, {"docassemble.base.thread_context": None}, clear=False
        ):
            with self._layout({}):
                with (
                    patch.object(docassemble_compat, "initialize_interview_context"),
                    patch.object(docassemble_compat, "_load_custom_datatypes"),
                ):
                    with docassemble_compat._runtime_context():
                        pass


class TestNativeGithubCompatibility(unittest.TestCase):
    def test_existing_repository_missing_branch_422_is_missing_ref(self):
        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                self.calls.append(url)
                if url.endswith("/commits/weaver-new-branch"):
                    return {
                        "status": "422"
                    }, b'{"message":"No commit found for SHA: weaver-new-branch"}'
                return {"status": "200"}, b'{"default_branch":"main","private":true}'

        http = FakeHttp()
        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=http
        ):
            result = docassemble_compat.get_github_repository_snapshot(
                repository_url=(
                    "https://github.com/Example/docassemble-MatrixAcceptance"
                ),
                user_id=7,
                ref="weaver-new-branch",
                allow_missing=True,
            )

        self.assertTrue(result["missing"])
        self.assertTrue(result["repository_exists"])
        self.assertEqual(result["branch"], "weaver-new-branch")
        self.assertEqual(result["default_branch"], "main")
        self.assertEqual(result["files"], {})
        self.assertEqual(len(http.calls), 2)

    def test_branch_listing_reads_public_repositories_anonymously(self):
        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                if url.endswith("/branches?per_page=100"):
                    return {"status": "200"}, b'[{"name":"main"},{"name":"draft"}]'
                return {"status": "200"}, b'{"default_branch":"main"}'

        httplib2 = types.SimpleNamespace(Http=FakeHttp)
        with (
            patch.object(
                docassemble_compat,
                "_github_authorized_http",
                side_effect=docassemble_compat.GithubCredentialError("not connected"),
            ),
            patch.object(
                docassemble_compat.importlib, "import_module", return_value=httplib2
            ),
        ):
            with self.assertRaises(docassemble_compat.GithubCredentialError):
                docassemble_compat.get_github_repository_branches(
                    owner="Example", repository="docassemble-Forms"
                )
            result = docassemble_compat.get_github_repository_branches(
                owner="Example", repository="docassemble-Forms", allow_anonymous=True
            )
        self.assertEqual(result["branches"], ["main", "draft"])

    def test_branch_head_lists_paths_without_downloading_files(self):
        class FakeHttp:
            def __init__(self):
                self.urls = []

            def request(self, url, method, headers=None, body=None):
                self.urls.append(url)
                if "/commits/" in url:
                    if url.endswith("/commits/new"):
                        return {
                            "status": "422"
                        }, b'{"message":"No commit found for SHA: new"}'
                    return {
                        "status": "200"
                    }, b'{"sha":"head-sha","commit":{"tree":{"sha":"tree-sha"}}}'
                if "/git/trees/" in url:
                    return {"status": "200"}, (
                        b'{"tree":[{"path":"README.md","type":"blob"},'
                        b'{"path":"docassemble","type":"tree"},'
                        b'{"path":"setup.py","type":"blob"}]}'
                    )
                return {"status": "200"}, b'{"default_branch":"trunk"}'

        http = FakeHttp()
        url = "https://github.com/Example/docassemble-Forms"
        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=http
        ):
            head = docassemble_compat.get_github_branch_head(
                repository_url=url, ref="main", user_id=7
            )
            missing = docassemble_compat.get_github_branch_head(
                repository_url=url, ref="new", user_id=7
            )
        self.assertEqual(head["sha"], "head-sha")
        self.assertEqual(set(head["files"]), {"README.md", "setup.py"})
        self.assertFalse(head["missing"])
        self.assertTrue(missing["missing"])
        self.assertTrue(missing["repository_exists"])
        self.assertEqual(missing["default_branch"], "trunk")
        self.assertFalse(any("tarball" in u or "codeload" in u for u in http.urls))

    def test_merge_base_reads_github_compare(self):
        class FakeHttp:
            def __init__(self, status, body):
                self.status, self.body, self.urls = status, body, []

            def request(self, url, method, headers=None, body=None):
                self.urls.append(url)
                return {"status": self.status}, self.body

        shared = FakeHttp("200", b'{"merge_base_commit":{"sha":"fork-sha"}}')
        unrelated = FakeHttp("404", b'{"message":"No common ancestor"}')
        for http, expected in ((shared, "fork-sha"), (unrelated, None)):
            with patch.object(
                docassemble_compat, "_github_authorized_http", return_value=http
            ):
                self.assertEqual(
                    docassemble_compat.get_github_merge_base(
                        repository_url="https://github.com/Example/docassemble-Forms",
                        base="synced-sha",
                        head="feature/x",
                        user_id=7,
                    ),
                    expected,
                )
        self.assertEqual(
            shared.urls,
            [
                "https://api.github.com/repos/Example/docassemble-Forms"
                "/compare/synced-sha...feature%2Fx"
            ],
        )

    def test_unrelated_github_422_is_not_treated_as_missing_branch(self):
        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                if "/commits/weaver-new-branch" in url:
                    return {"status": "422"}, b'{"message":"Invalid request"}'
                return {"status": "200"}, b'{"default_branch":"main","private":true}'

        with patch.object(
            docassemble_compat,
            "_github_authorized_http",
            return_value=FakeHttp(),
        ):
            with self.assertRaisesRegex(
                docassemble_compat.DocassembleCompatibilityError,
                "could not read weaver-new-branch",
            ):
                docassemble_compat.get_github_repository_snapshot(
                    repository_url=(
                        "https://github.com/Example/docassemble-MatrixAcceptance"
                    ),
                    user_id=7,
                    ref="weaver-new-branch",
                    allow_missing=True,
                )

    def test_repository_snapshot_uses_one_archive_download(self):
        archive_buffer = io.BytesIO()
        with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
            for path, content in (
                (
                    "repo-root/docassemble/PublicForms/data/questions/main.yml",
                    b"question: Hello\n",
                ),
                ("repo-root/README.md", b"ignored"),
                ("repo-root/LICENSE", b"All rights reserved"),
            ):
                info = tarfile.TarInfo(path)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                self.calls.append((url, method))
                if url.endswith("/tarball/commit-sha"):
                    return {"status": "200"}, archive_buffer.getvalue()
                if "/commits/main" in url:
                    return {"status": "200"}, b'{"sha": "commit-sha"}'
                return {
                    "status": "200"
                }, b'{"default_branch": "main", "private": false}'

        http = FakeHttp()
        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=http
        ):
            result = docassemble_compat.get_github_repository_snapshot(
                repository_url="https://github.com/OtherOrg/docassemble-PublicForms",
                user_id=7,
            )

        self.assertEqual(result["sha"], "commit-sha")
        self.assertEqual(
            result["files"],
            {
                "docassemble/PublicForms/data/questions/main.yml": b"question: Hello\n",
                "LICENSE": b"All rights reserved",
            },
        )
        self.assertEqual(len(http.calls), 3)
        self.assertFalse(any("/git/blobs/" in url for url, _method in http.calls))

    def test_public_snapshot_needs_no_github_api_or_oauth_connection(self):
        archive_buffer = io.BytesIO()
        content = b"question: Public interview\n"
        with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo(
                "repo-root/docassemble/PublicForms/data/questions/main.yml"
            )
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                self.calls.append(url)
                return {"status": "200"}, archive_buffer.getvalue()

        http = FakeHttp()
        with (
            patch.object(
                docassemble_compat,
                "_github_authorized_http",
                side_effect=docassemble_compat.GithubCredentialError("not connected"),
            ),
            patch.object(
                docassemble_compat.importlib,
                "import_module",
                return_value=types.SimpleNamespace(Http=lambda: http),
            ),
            patch.object(
                docassemble_compat.subprocess,
                "run",
                return_value=types.SimpleNamespace(
                    returncode=0,
                    stdout="a" * 40 + "\tHEAD\n",
                    stderr="",
                ),
            ) as ls_remote,
        ):
            result = docassemble_compat.get_github_repository_snapshot(
                repository_url="https://github.com/OtherOrg/docassemble-PublicForms",
                user_id=7,
            )

        self.assertEqual(result["branch"], "HEAD")
        self.assertEqual(result["sha"], "a" * 40)
        self.assertEqual(len(http.calls), 1)
        self.assertTrue(http.calls[0].startswith("https://codeload.github.com/"))
        self.assertNotIn("api.github.com", http.calls[0])
        ls_remote.assert_called_once()

    def test_public_snapshot_reports_git_resolution_failures(self):
        failures = (
            (
                subprocess.TimeoutExpired(["git", "ls-remote"], 30),
                "took too long",
            ),
            (OSError("git could not start"), "could not run Git"),
        )
        for failure, message in failures:
            with self.subTest(failure=type(failure).__name__):
                with (
                    patch.object(
                        docassemble_compat,
                        "_github_authorized_http",
                        side_effect=docassemble_compat.GithubCredentialError(
                            "not connected"
                        ),
                    ),
                    patch.object(
                        docassemble_compat.importlib,
                        "import_module",
                        return_value=types.SimpleNamespace(Http=lambda: object()),
                    ),
                    patch.object(
                        docassemble_compat.subprocess,
                        "run",
                        side_effect=failure,
                    ),
                ):
                    with self.assertRaisesRegex(
                        docassemble_compat.DocassembleCompatibilityError, message
                    ):
                        docassemble_compat.get_github_repository_snapshot(
                            repository_url=(
                                "https://github.com/OtherOrg/docassemble-PublicForms"
                            ),
                            user_id=7,
                        )

    def test_repository_snapshot_rejects_nested_data_files(self):
        archive_buffer = io.BytesIO()
        with tarfile.open(fileobj=archive_buffer, mode="w:gz") as archive:
            for path, content in (
                (
                    "repo-root/docassemble/PublicForms/data/questions/main.yml",
                    b"question: Hello\n",
                ),
                (
                    "repo-root/docassemble/PublicForms/data/static/images/logo.svg",
                    b"<svg></svg>",
                ),
            ):
                info = tarfile.TarInfo(path)
                info.size = len(content)
                archive.addfile(info, io.BytesIO(content))

        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                if url.endswith("/tarball/commit-sha"):
                    return {"status": "200"}, archive_buffer.getvalue()
                if "/commits/main" in url:
                    return {"status": "200"}, b'{"sha": "commit-sha"}'
                return {
                    "status": "200"
                }, b'{"default_branch": "main", "private": false}'

        with patch.object(
            docassemble_compat,
            "_github_authorized_http",
            return_value=FakeHttp(),
        ):
            with self.assertRaisesRegex(
                docassemble_compat.DocassembleCompatibilityError, "nested files"
            ):
                docassemble_compat.get_github_repository_snapshot(
                    repository_url=(
                        "https://github.com/OtherOrg/docassemble-PublicForms"
                    ),
                    user_id=7,
                )

    def test_repository_url_is_not_limited_to_connected_owner(self):
        parsed = docassemble_compat.normalize_github_repository_url(
            "https://github.com/CompletelyDifferentOrg/docassemble-Public.git"
        )
        self.assertEqual(parsed["owner"], "CompletelyDifferentOrg")
        self.assertEqual(
            parsed["url"],
            "https://github.com/CompletelyDifferentOrg/docassemble-Public",
        )
        with self.assertRaises(ValueError):
            docassemble_compat.normalize_github_repository_url(
                "https://example.com/not-github/repository"
            )

    def _app_for_layout(self, layout):
        app = Flask(f"github-{layout}")
        app.config["USE_GITHUB"] = True
        if layout == "1.10.x":
            app.add_url_rule(
                "/playground/github",
                endpoint="develop.github_menu",
                view_func=lambda: "github",
            )
        else:
            app.add_url_rule(
                "/github",
                endpoint="github_menu",
                view_func=lambda: "github",
            )
        return app

    def test_native_github_configuration_resolves_on_19_and_110(self):
        redis = types.SimpleNamespace(get=lambda key: b'{"shared": true, "orgs": true}')
        for layout in ("1.9.x", "1.10.x"):
            with self.subTest(layout=layout):
                app = self._app_for_layout(layout)
                with app.test_request_context("/"):
                    with (
                        patch.object(
                            docassemble_compat, "get_flask_app", return_value=app
                        ),
                        patch.object(
                            docassemble_compat,
                            "get_redis_client",
                            return_value=redis,
                        ),
                    ):
                        status = docassemble_compat.get_native_github_integration(7)

                self.assertTrue(status["enabled"])
                self.assertTrue(status["connected"])
                self.assertTrue(status["organizations_enabled"])
                self.assertTrue(status["configure_url"])

    def test_native_github_status_reports_disabled_configuration(self):
        app = self._app_for_layout("1.10.x")
        app.config["USE_GITHUB"] = False
        with app.test_request_context("/"):
            with patch.object(docassemble_compat, "get_flask_app", return_value=app):
                status = docassemble_compat.get_native_github_integration(7)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["connected"])

    def test_workflow_authorization_uses_native_callback_state_on_both_layouts(self):
        for layout in ("1.9.x", "1.10.x"):
            with self.subTest(layout=layout):
                app = self._app_for_layout(layout)
                app.secret_key = "test-only"
                app.config["ENABLE_PLAYGROUND"] = True
                endpoint = (
                    "develop.github_configure"
                    if layout == "1.10.x"
                    else "github_configure"
                )
                app.add_url_rule(
                    "/github_configure",
                    endpoint=endpoint,
                    view_func=lambda: "configure",
                )
                states = []
                flow = types.SimpleNamespace(
                    scope="repo admin:public_key read:user user:email read:org",
                    step1_get_authorize_url=lambda state: states.append(state)
                    or "https://github.com/login/oauth/authorize",
                )
                with (
                    app.test_request_context("/al/editor/github/authorize"),
                    patch.object(docassemble_compat, "get_flask_app", return_value=app),
                    patch.object(
                        docassemble_compat,
                        "_first_webapp_attr",
                        return_value=lambda: flow,
                    ),
                ):
                    url = docassemble_compat.github_authorization_url()
                    next_step = json.loads(session["github_next"])
                    self.assertEqual(
                        next_step,
                        {
                            "state": states[0],
                            "path": "/github_configure",
                            "arguments": {},
                        },
                    )
                    self.assertGreaterEqual(len(states[0]), 32)
                    self.assertEqual(url, "https://github.com/login/oauth/authorize")
                    self.assertEqual(
                        set(flow.scope.split()),
                        {
                            "repo",
                            "admin:public_key",
                            "read:user",
                            "user:email",
                            "read:org",
                            "workflow",
                        },
                    )
                    docassemble_compat.github_authorization_url()
                    self.assertNotEqual(states[0], states[1])
                    self.assertEqual(flow.scope.split().count("workflow"), 1)

    def test_github_errors_keep_operation_context(self):
        self.assertEqual(
            docassemble_compat._github_error_message(
                {"message": "Not Found"}, "GitHub could not create the package tree"
            ),
            "GitHub could not create the package tree: Not Found",
        )

    def test_publish_owners_include_personal_account_and_paginated_orgs(self):
        class FakeHttp:
            def __init__(self):
                self.responses = [
                    ({"status": "200"}, {"login": "ada"}),
                    (
                        {
                            "status": "200",
                            "link": '<https://api.github.com/user/orgs?page=2>; rel="next"',
                        },
                        [{"login": "LegalAid"}],
                    ),
                    ({"status": "200"}, [{"login": "CourtForms"}]),
                ]

            def request(self, url, method, headers=None, body=None):
                response, payload = self.responses.pop(0)
                return response, json.dumps(payload).encode()

        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=FakeHttp()
        ):
            owners = docassemble_compat.get_github_publish_owners()

        self.assertEqual(
            owners,
            [
                {"login": "ada", "type": "user"},
                {"login": "LegalAid", "type": "organization"},
                {"login": "CourtForms", "type": "organization"},
            ],
        )

    def test_default_github_owner_is_the_first_organization(self):
        def default_owner(owners):
            with patch.object(
                docassemble_compat, "get_github_publish_owners", return_value=owners
            ):
                return docassemble_compat.get_default_github_owner(user_id=7)

        ada = {"login": "ada", "type": "user"}
        self.assertEqual(
            default_owner(
                [
                    ada,
                    {"login": "LegalAid", "type": "organization"},
                    {"login": "CourtForms", "type": "organization"},
                ]
            ),
            "LegalAid",
        )
        self.assertEqual(default_owner([ada]), "ada")
        self.assertEqual(docassemble_compat.default_github_owner([]), "")
        orgs = [
            ada,
            {"login": "LegalAid", "type": "organization"},
            {"login": "SuffolkLITLab", "type": "organization"},
        ]
        # The server's owner wins when the user can push to it...
        self.assertEqual(
            docassemble_compat.default_github_owner(orgs, "suffolklitlab"),
            "SuffolkLITLab",
        )
        # ...and is ignored when they cannot.
        self.assertEqual(
            docassemble_compat.default_github_owner(orgs, "CourtForms"), "LegalAid"
        )

    def test_default_github_owner_is_blank_without_github(self):
        with patch.object(
            docassemble_compat,
            "get_github_publish_owners",
            side_effect=docassemble_compat.GithubCredentialError("not connected"),
        ):
            self.assertEqual(docassemble_compat.get_default_github_owner(user_id=7), "")

    def test_repository_branches_include_all_pages_and_default_branch(self):
        urls = []

        class FakeHttp:
            responses = [
                ({"status": "200"}, {"default_branch": "develop"}),
                (
                    {
                        "status": "200",
                        "link": '<https://api.github.com/repos/LegalAid/docassemble-Housing/branches?per_page=100&page=2>; rel="next"',
                    },
                    [{"name": "main"}, {"name": "develop"}],
                ),
                ({"status": "200"}, [{"name": "feature/housing"}]),
            ]

            def request(self, url, method, headers=None, body=None):
                urls.append(url)
                response, payload = self.responses.pop(0)
                return response, json.dumps(payload).encode()

        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=FakeHttp()
        ):
            result = docassemble_compat.get_github_repository_branches(
                owner="LegalAid", repository="docassemble-Housing", user_id=42
            )
        self.assertEqual(result["default_branch"], "develop")
        self.assertEqual(result["branches"], ["main", "develop", "feature/housing"])
        self.assertEqual(len(urls), 3)

    def test_missing_repository_has_no_existing_branches(self):
        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                return {"status": "404"}, b'{"message":"Not Found"}'

        with patch.object(
            docassemble_compat, "_github_authorized_http", return_value=FakeHttp()
        ):
            result = docassemble_compat.get_github_repository_branches(
                owner="LegalAid", repository="docassemble-Housing"
            )
        self.assertEqual(result["repository_exists"], False)
        self.assertEqual(result["branches"], [])

    def test_malformed_github_credential_is_reported_as_expired_connection(self):
        class BrokenStorage:
            def __init__(self, **kwargs):
                pass

            def get(self):
                raise json.JSONDecodeError("Expecting value", "", 0)

        with patch.object(
            docassemble_compat,
            "_first_webapp_attr",
            return_value=BrokenStorage,
        ):
            with self.assertRaises(docassemble_compat.GithubCredentialError) as raised:
                docassemble_compat._github_authorized_http()

        self.assertIn("reconnect it in Docassemble", str(raised.exception))

    def test_background_github_credentials_are_loaded_for_explicit_user(self):
        requested_keys = []

        class FakeRedis:
            def get(self, key):
                requested_keys.append(key)
                return b'{"access_token": "worker-token"}'

        authorized_http = object()

        class FakeCredentials:
            invalid = False

            def authorize(self, http):
                self.http = http
                return authorized_http

        parsed_values = []

        class FakeCredentialFactory:
            @staticmethod
            def new_from_json(value):
                parsed_values.append(value)
                return FakeCredentials()

        def fake_import(module_name):
            if module_name == "oauth2client.client":
                return types.SimpleNamespace(Credentials=FakeCredentialFactory)
            if module_name == "httplib2":
                return types.SimpleNamespace(Http=lambda: object())
            raise AssertionError(f"Unexpected import: {module_name}")

        with (
            patch.object(
                docassemble_compat, "get_redis_client", return_value=FakeRedis()
            ),
            patch.object(
                docassemble_compat.importlib, "import_module", side_effect=fake_import
            ),
            patch.object(
                docassemble_compat,
                "_first_webapp_attr",
                side_effect=AssertionError(
                    "Background credential lookup must not use current_user storage"
                ),
            ),
        ):
            result = docassemble_compat._github_authorized_http(user_id=7)

        self.assertIs(result, authorized_http)
        self.assertEqual(requested_keys, ["da:github:userid:7"])
        self.assertEqual(parsed_values, ['{"access_token": "worker-token"}'])

    def test_expired_github_token_is_refreshed_as_json_and_saved(self):
        """oauth2client cannot parse GitHub's default form-encoded refresh."""

        class FakeCredentials:
            access_token_expired = True
            invalid = False
            access_token = "old-access"
            refresh_token = "old-refresh"
            token_uri = "https://github.com/login/oauth/access_token"
            client_id = "client"
            client_secret = "secret"
            token_expiry = None

            def to_json(self):
                return json.dumps(
                    {
                        "access_token": self.access_token,
                        "refresh_token": self.refresh_token,
                    }
                )

            def authorize(self, http):
                return ("authorized", self.access_token)

        class FakeHttp:
            calls = []

            def __init__(self, status="200", payload=None):
                self.status = status
                self.payload = payload

            def request(self, url, method, headers=None, body=None):
                FakeHttp.calls.append((url, method, headers, body))
                return {"status": self.status}, json.dumps(self.payload).encode()

        class FakeRedis:
            def __init__(self):
                self.saved = {}

            def get(self, key):
                return self.saved.get(
                    key, b"{}" if "userid" in key and "lock" not in key else None
                )

            def set(self, key, value, nx=False, ex=None):
                if nx and key in self.saved:
                    return False
                self.saved[key] = value
                return True

            def delete(self, key):
                self.saved.pop(key, None)

        credentials = FakeCredentials()
        redis = FakeRedis()
        oauth_client = types.SimpleNamespace(
            Credentials=types.SimpleNamespace(new_from_json=lambda raw: credentials)
        )
        renewed = {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": "28800",
        }
        httplib2 = types.SimpleNamespace(Http=lambda: FakeHttp(payload=renewed))
        modules = {"oauth2client.client": oauth_client, "httplib2": httplib2}
        with (
            patch.object(docassemble_compat, "get_redis_client", return_value=redis),
            patch.object(
                docassemble_compat.importlib, "import_module", side_effect=modules.get
            ),
        ):
            result = docassemble_compat._github_authorized_http(user_id=7)

        self.assertEqual(result, ("authorized", "new-access"))
        url, method, headers, body = FakeHttp.calls[-1]
        self.assertEqual((url, method), (credentials.token_uri, "POST"))
        self.assertEqual(headers["Accept"], "application/json")
        self.assertIn("grant_type=refresh_token", body)
        self.assertIn("refresh_token=old-refresh", body)
        # GitHub retires the old refresh token, so the new one must be kept.
        self.assertEqual(
            json.loads(redis.saved["da:github:userid:7"]),
            {"access_token": "new-access", "refresh_token": "new-refresh"},
        )
        self.assertIsNotNone(credentials.token_expiry)
        # The lock is released for the next renewal.
        self.assertFalse([key for key in redis.saved if "lock" in key])

        credentials.access_token_expired = True
        httplib2.Http = lambda: FakeHttp(payload={"error": "bad_refresh_token"})
        with (
            patch.object(docassemble_compat, "get_redis_client", return_value=redis),
            patch.object(
                docassemble_compat.importlib, "import_module", side_effect=modules.get
            ),
        ):
            with self.assertRaisesRegex(
                docassemble_compat.GithubCredentialError, "reconnect"
            ):
                docassemble_compat._github_authorized_http(user_id=7)

    def test_request_that_waited_for_a_renewal_uses_the_saved_token(self):
        """Refresh tokens work once; a second refresh would disconnect GitHub."""

        class FakeCredentials:
            def __init__(self, token, expired):
                self.access_token = token
                self.access_token_expired = expired
                self.invalid = False

            def authorize(self, http):
                return ("authorized", self.access_token)

        stale = FakeCredentials("old-access", expired=True)
        renewed_elsewhere = FakeCredentials("new-access", expired=False)
        loaded = iter([stale, renewed_elsewhere])
        oauth_client = types.SimpleNamespace(
            Credentials=types.SimpleNamespace(new_from_json=lambda raw: next(loaded))
        )

        class NoHttp:
            def request(self, *args, **kwargs):
                raise AssertionError("the retired refresh token must not be used")

        class FakeRedis:
            def __init__(self):
                self.values = {"da:github:userid:7": b"{}"}

            def get(self, key):
                return self.values.get(key)

            def set(self, key, value, nx=False, ex=None):
                if nx and key in self.values:
                    return False
                self.values[key] = value
                return True

            def delete(self, key):
                self.values.pop(key, None)

        httplib2 = types.SimpleNamespace(Http=NoHttp)
        modules = {"oauth2client.client": oauth_client, "httplib2": httplib2}
        redis = FakeRedis()
        with (
            patch.object(docassemble_compat, "get_redis_client", return_value=redis),
            patch.object(
                docassemble_compat.importlib, "import_module", side_effect=modules.get
            ),
        ):
            result = docassemble_compat._github_authorized_http(user_id=7)
        self.assertEqual(result, ("authorized", "new-access"))

        # A renewal that never finishes times out rather than hanging.
        redis.values["da:github:weaver-refresh-lock:userid:7"] = b"someone-else"
        loaded = iter([FakeCredentials("old-access", expired=True)])
        clock = iter([0, 5, 20])
        with (
            patch.object(docassemble_compat, "get_redis_client", return_value=redis),
            patch.object(
                docassemble_compat.importlib, "import_module", side_effect=modules.get
            ),
            patch.object(docassemble_compat.time, "monotonic", lambda: next(clock)),
            patch.object(docassemble_compat.time, "sleep", lambda seconds: None),
        ):
            with self.assertRaisesRegex(
                docassemble_compat.GithubCredentialError, "try again"
            ):
                docassemble_compat._github_authorized_http(user_id=7)
        # Someone else's lock is left alone.
        self.assertEqual(
            redis.values["da:github:weaver-refresh-lock:userid:7"], b"someone-else"
        )

    def test_missing_organization_repository_is_created_under_that_org(self):
        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                self.calls.append((url, method, json.loads(body) if body else None))
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                return (
                    {"status": "201"},
                    b'{"html_url": "https://github.com/LegalAid/docassemble-HousingForms"}',
                )

        http = FakeHttp()
        with (
            patch.object(
                docassemble_compat,
                "get_github_publish_owners",
                return_value=[
                    {"login": "ada", "type": "user"},
                    {"login": "LegalAid", "type": "organization"},
                ],
            ),
            patch.object(
                docassemble_compat, "_github_authorized_http", return_value=http
            ),
        ):
            repository = docassemble_compat.ensure_github_repository(
                owner="LegalAid",
                repository="docassemble-HousingForms",
                description="Housing forms",
            )

        self.assertEqual(
            http.calls[1],
            (
                "https://api.github.com/orgs/LegalAid/repos",
                "POST",
                {
                    "name": "docassemble-HousingForms",
                    "description": "Housing forms",
                    "auto_init": True,
                },
            ),
        )
        self.assertTrue(repository["created_by_weaver"])

    PACKAGE_INFO = {
        "dependencies": [],
        "description": "Housing forms",
        "license": "MIT License",
        "interview_files": ["main.yml"],
        "template_files": [],
        "module_files": [],
        "static_files": [],
        "sources_files": [],
    }

    def _fake_package_builder(self, filenames=("README.md",)):
        """Stand in for Docassemble's ``make_package_dir``.

        The real builder writes into the ``directory`` the caller supplies, so
        the fake must too — that is what lets Weaver clean up after a failure.
        """
        staging_directories = []

        def fake_make_package_dir(
            pkgname, info, author_info, directory=None, current_project="default"
        ):
            self.assertIsNotNone(directory, "Weaver must own the staging directory")
            staging_directories.append(directory)
            package_directory = Path(directory) / f"docassemble-{pkgname}"
            package_directory.mkdir()
            for filename in filenames:
                target = package_directory / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f"# {filename}\n", encoding="utf-8")
            return directory

        return fake_make_package_dir, staging_directories

    def test_corrupt_imported_license_stops_generation(self):
        with self.assertRaisesRegex(ValueError, "saved LICENSE"):
            docassemble_compat._original_license(
                {
                    "license": "MIT License",
                    "weaver_imported_license": {
                        "name": "MIT License",
                        "content_b64": "!",
                    },
                }
            )

    def test_imported_license_survives_download_and_publish(self):
        from .playground_publish import _imported_license
        import yaml

        for notice in (
            b"All rights reserved",
            b"NO PERMISSION GRANTED. LIMITS APPLY.\r\n",
            b"MIT License\nCopyright (c) Original Author\n",
        ):
            with self.subTest(notice=notice):
                imported = _imported_license({"LICENSE": notice})
                info = yaml.safe_load(
                    yaml.safe_dump(
                        {**self.PACKAGE_INFO, **json.loads(json.dumps(imported))}
                    )
                )
                args = dict(
                    package="HousingForms",
                    project="Housing",
                    user_id=7,
                    package_info=info,
                    author_name="Ada",
                    author_email="ada@example.com",
                )
                builder, _ = self._fake_package_builder(("LICENSE", "README.md"))
                with patch.object(
                    docassemble_compat, "_first_webapp_attr", return_value=builder
                ):
                    snapshot = docassemble_compat.build_github_package_snapshot(**args)
                    self.assertEqual(snapshot["LICENSE"]["content"], notice)
                    native = io.BytesIO()
                    with zipfile.ZipFile(native, "w", zipfile.ZIP_DEFLATED) as initial:
                        initial.writestr(
                            "docassemble-HousingForms/LICENSE", b"generated"
                        )
                        initial.writestr(
                            "docassemble-HousingForms/main.yml", b"# untouched"
                        )
                    with (
                        patch.object(
                            docassemble_compat,
                            "_first_webapp_attr",
                            return_value=lambda *a, **kw: native,
                        ),
                        docassemble_compat.build_project_zip(**args) as output,
                        zipfile.ZipFile(output) as archive,
                    ):
                        self.assertEqual(
                            archive.read("docassemble-HousingForms/LICENSE"), notice
                        )
                        self.assertEqual(
                            archive.read("docassemble-HousingForms/main.yml"),
                            b"# untouched",
                        )
                    self.assertTrue(native.closed)
                    info["license"] = "Apache-2.0"
                    self.assertIsNone(docassemble_compat._original_license(info))

    def _publish(self, http, builder, **overrides):
        arguments = {
            "owner": "LegalAid",
            "repository": "docassemble-HousingForms",
            "package": "HousingForms",
            "project": "Housing",
            "user_id": 7,
            "package_info": dict(self.PACKAGE_INFO),
            "author_name": "Ada",
            "author_email": "ada@example.com",
            "branch": "main",
            "commit_message": "Publish housing forms",
        }
        arguments.update(overrides)
        with (
            patch.object(
                docassemble_compat, "_first_webapp_attr", return_value=builder
            ),
            patch.object(
                docassemble_compat, "_github_authorized_http", return_value=http
            ) as authorized,
        ):
            result = docassemble_compat.publish_github_package(**arguments)
        authorized.assert_called_once_with(user_id=arguments["user_id"])
        return result

    @staticmethod
    def _body_for(http, suffix, method="POST"):
        return next(
            body
            for url, called_method, body in http.calls
            if called_method == method and url.endswith(suffix)
        )

    def test_publish_github_package_creates_a_commit_on_a_new_branch(self):
        builder, staging_directories = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                return {"status": "201"}, b'{"ref": "refs/heads/main"}'

        http = FakeHttp()
        result = self._publish(http, builder)

        self.assertEqual(result, {"sha": "commit-sha", "branch": "main", "files": 1})
        self.assertEqual(http.calls[0][1], "GET")
        self.assertEqual(http.calls[-1][1], "POST")
        self.assertEqual(http.calls[-1][2]["ref"], "refs/heads/main")
        self.assertTrue(staging_directories)
        self.assertFalse(Path(staging_directories[0]).exists())

    def test_retry_after_lost_commit_response_refuses_duplicate_publish(self):
        builder, _staging_directories = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []
                self.branch_sha = "original-branch-sha"
                self.commit_count = 0
                self.ref_update_count = 0

            def request(self, url, method, headers=None, body=None):
                self.calls.append((url, method))
                if method == "GET" and url.endswith("/git/ref/heads/main"):
                    return (
                        {"status": "200"},
                        json.dumps({"object": {"sha": self.branch_sha}}).encode(),
                    )
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha":"blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha":"tree-sha"}'
                if url.endswith("/git/commits"):
                    self.commit_count += 1
                    return {"status": "201"}, b'{"sha":"published-commit-sha"}'
                if method == "PATCH" and url.endswith("/git/refs/heads/main"):
                    self.ref_update_count += 1
                    self.branch_sha = "published-commit-sha"
                    if self.ref_update_count == 1:
                        raise TimeoutError(
                            "simulated lost response after branch update"
                        )
                    return {"status": "200"}, b'{"ref":"refs/heads/main"}'
                raise AssertionError((url, method))

        http = FakeHttp()
        with self.assertRaisesRegex(TimeoutError, "lost response"):
            self._publish(
                http,
                builder,
                expected_remote_sha="original-branch-sha",
            )

        with self.assertRaisesRegex(ValueError, "changed after the publish preview"):
            self._publish(
                http,
                builder,
                expected_remote_sha="original-branch-sha",
            )

        self.assertEqual(http.commit_count, 1)
        self.assertEqual(http.ref_update_count, 1)

    def test_workflow_tree_rejection_preserves_existing_workflows_and_commits_other_files(
        self,
    ):
        builder, staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self, fail_retry=False, truncated=False, missing_parent=False):
                self.trees = []
                self.fail_retry = fail_retry
                self.truncated = truncated
                self.updated = False
                self.missing_parent = missing_parent

            def request(self, url, method, headers=None, body=None):
                if url.endswith("?recursive=1"):
                    return {"status": "200"}, json.dumps(
                        {
                            "truncated": self.truncated,
                            "tree": [
                                {
                                    "path": ".github/workflows/test.yml",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "existing-workflow",
                                },
                                {
                                    "path": ".github/workflows/other.yml",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "other-workflow",
                                },
                                {
                                    "path": "deleted.txt",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "deleted",
                                },
                            ],
                        }
                    ).encode()
                if method == "GET":
                    if self.missing_parent:
                        return {"status": "404"}, b'{"message": "Not Found"}'
                    return {"status": "200"}, b'{"object": {"sha": "parent"}}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob"}'
                if url.endswith("/git/trees"):
                    self.trees.append(json.loads(body)["tree"])
                    if len(self.trees) == 2 and not self.fail_retry:
                        return {"status": "201"}, b'{"sha": "tree"}'
                    return {
                        "status": "404",
                        "x-oauth-scopes": "repo, read:org",
                    }, b'{"message": "Not Found"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit"}'
                if url.endswith("/git/refs"):
                    self.updated = True
                    return {"status": "201"}, b"{}"
                if method == "PATCH":
                    self.updated = True
                    return {"status": "200"}, b"{}"
                raise AssertionError(url)

        http = FakeHttp()
        result = self._publish(
            http,
            builder,
            extra_repository_files={".github/workflows/test.yml": "name: Test\n"},
        )
        self.assertTrue(http.updated)
        self.assertEqual(result["files"], 3)
        self.assertEqual(result["skipped_workflows"], [".github/workflows/test.yml"])
        self.assertIn("other project files were published", result["warnings"][0])
        entries = {entry["path"]: entry["sha"] for entry in http.trees[1]}
        self.assertEqual(
            entries,
            {
                "README.md": "blob",
                ".github/workflows/test.yml": "existing-workflow",
                ".github/workflows/other.yml": "other-workflow",
            },
        )
        self.assertFalse(Path(staging[0]).exists())
        http = FakeHttp(missing_parent=True)
        result = self._publish(
            http,
            builder,
            extra_repository_files={".github/workflows/test.yml": "name: Test\n"},
        )
        self.assertTrue(http.updated)
        self.assertEqual(result["files"], 1)
        self.assertEqual([entry["path"] for entry in http.trees[1]], ["README.md"])
        self.assertTrue(result["warnings"])
        for http in (FakeHttp(fail_retry=True), FakeHttp(truncated=True)):
            with self.subTest(fail_retry=http.fail_retry, truncated=http.truncated):
                with self.assertRaises(
                    docassemble_compat.DocassembleCompatibilityError
                ):
                    self._publish(
                        http,
                        builder,
                        extra_repository_files={
                            ".github/workflows/test.yml": "name: Test\n"
                        },
                    )
                self.assertFalse(http.updated)
        with self.assertRaisesRegex(
            docassemble_compat.DocassembleCompatibilityError,
            "GitHub could not create the package tree: Not Found",
        ):
            self._publish(FakeHttp(), builder)

    def test_publish_github_package_can_add_github_only_files(self):
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                return {"status": "201"}, b'{"ref": "refs/heads/main"}'

        http = FakeHttp()
        result = self._publish(
            http,
            builder,
            extra_repository_files={
                ".github/workflows/run_interview_tests.yml": "name: ALKiln\n"
            },
        )

        self.assertEqual(result["files"], 2)
        paths = [entry["path"] for entry in self._body_for(http, "/git/trees")["tree"]]
        self.assertIn(".github/workflows/run_interview_tests.yml", paths)

    def test_publish_github_package_initializes_an_empty_repository(self):
        """A repository Weaver just created has no commits.

        GitHub answers git-data reads on such a repository with 409 "Git
        Repository is empty", including blob writes.  The Contents API can
        create the required initial commit before the Git Database upload.
        """
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    return (
                        {"status": "409"},
                        b'{"message": "Git Repository is empty."}',
                    )
                if method == "PUT" and url.endswith("/contents/.gitkeep"):
                    return (
                        {"status": "201"},
                        b'{"commit": {"sha": "initial-commit-sha"}}',
                    )
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "first-commit-sha"}'
                if method == "PATCH" and url.endswith("/git/refs/heads/main"):
                    return {"status": "200"}, b'{"ref": "refs/heads/main"}'
                return {"status": "400"}, b'{"message": "Unexpected call"}'

        http = FakeHttp()
        result = self._publish(http, builder, default_branch="main")

        self.assertEqual(
            result, {"sha": "first-commit-sha", "branch": "main", "files": 1}
        )
        self.assertEqual(
            self._body_for(http, "/contents/.gitkeep", method="PUT"),
            {
                "message": "Initialize repository for ALWeaver publishing",
                "content": "Cg==",
            },
        )
        commit_body = self._body_for(http, "/git/commits")
        self.assertEqual(commit_body["parents"], ["initial-commit-sha"])
        self.assertEqual(
            self._body_for(http, "/git/refs/heads/main", method="PATCH"),
            {"sha": "first-commit-sha", "force": False},
        )

    def test_publish_github_package_creates_new_branch_from_default_branch(self):
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    if url.endswith("/git/ref/heads/feature/github"):
                        return {"status": "404"}, b'{"message": "Not Found"}'
                    if url.endswith("/git/ref/heads/main"):
                        return (
                            {"status": "200"},
                            b'{"object": {"sha": "main-commit-sha"}}',
                        )
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "new-commit-sha"}'
                if url.endswith("/git/refs"):
                    return {"status": "201"}, b'{"ref": "refs/heads/feature/github"}'
                return {"status": "400"}, b'{"message": "Unexpected call"}'

        http = FakeHttp()
        result = self._publish(
            http,
            builder,
            branch="feature/github",
            default_branch="main",
            commit_message="Publish housing forms on new branch",
            expected_remote_sha="main-commit-sha",
        )

        self.assertEqual(
            result, {"sha": "new-commit-sha", "branch": "feature/github", "files": 1}
        )
        self.assertEqual(
            self._body_for(http, "/git/commits")["parents"], ["main-commit-sha"]
        )
        self.assertEqual(http.calls[-1][1], "POST")
        self.assertEqual(
            http.calls[-1][0],
            "https://api.github.com/repos/LegalAid/docassemble-HousingForms/git/refs",
        )
        self.assertEqual(
            http.calls[-1][2],
            {"ref": "refs/heads/feature/github", "sha": "new-commit-sha"},
        )

    def test_publish_keeps_github_files_weaver_does_not_manage(self):
        """A workflow added on GitHub survives; one the author turned off goes."""
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self, tree_status="200"):
                self.calls = []
                self.tree_status = tree_status

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if url.endswith("?recursive=1"):
                    return {"status": self.tree_status}, json.dumps(
                        {
                            "truncated": False,
                            "tree": [
                                {
                                    "path": ".github/workflows/team_deploy.yml",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "team-deploy",
                                },
                                {
                                    "path": ".github/workflows/hall_monitor.yml",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "turned-off",
                                },
                                {
                                    "path": ".github/workflows/build_and_check.yml",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "stale-copy",
                                },
                                {
                                    "path": "docassemble/HousingForms/old.py",
                                    "mode": "100644",
                                    "type": "blob",
                                    "sha": "deleted-module",
                                },
                            ],
                        }
                    ).encode()
                if method == "GET":
                    return {"status": "200"}, b'{"object": {"sha": "parent"}}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "new-blob"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                if method == "PATCH":
                    return {"status": "200"}, b"{}"
                raise AssertionError(url)

        arguments = {
            "extra_repository_files": {
                ".github/workflows/build_and_check.yml": "name: Build\njobs: {}\n"
            },
            "preserved_path_prefixes": (".github/",),
            "managed_paths": [
                ".github/workflows/build_and_check.yml",
                ".github/workflows/hall_monitor.yml",
            ],
        }
        http = FakeHttp()
        self._publish(http, builder, **arguments)

        entries = {
            entry["path"]: entry["sha"]
            for entry in self._body_for(http, "/git/trees")["tree"]
        }
        self.assertEqual(
            entries,
            {
                "README.md": "new-blob",
                ".github/workflows/build_and_check.yml": "new-blob",
                ".github/workflows/team_deploy.yml": "team-deploy",
            },
        )

        # Publishing blind would delete whatever it could not read.
        http = FakeHttp(tree_status="500")
        with self.assertRaisesRegex(
            docassemble_compat.DocassembleCompatibilityError, "No commit was published"
        ):
            self._publish(http, builder, **arguments)
        self.assertFalse([call for call in http.calls if call[1] == "PATCH"])

    def test_publish_github_package_replaces_the_tree_so_deletions_propagate(self):
        """Publishing must not inherit the parent tree.

        The native publisher ran ``git add .`` inside a clone, so a file the
        author deleted or renamed in the Playground disappeared from the
        repository.  Passing ``base_tree`` here would silently keep it forever.
        """
        builder, _staging = self._fake_package_builder(
            filenames=("README.md", "setup.py")
        )

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    return (
                        {"status": "200"},
                        b'{"object": {"sha": "existing-commit-sha"}}',
                    )
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "next-commit-sha"}'
                if method == "PATCH":
                    return {"status": "200"}, b'{"ref": "refs/heads/main"}'
                return {"status": "400"}, b'{"message": "Unexpected call"}'

        http = FakeHttp()
        result = self._publish(http, builder)

        self.assertEqual(result["files"], 2)
        tree_body = self._body_for(http, "/git/trees")
        self.assertNotIn("base_tree", tree_body)
        self.assertEqual(
            sorted(entry["path"] for entry in tree_body["tree"]),
            ["README.md", "setup.py"],
        )
        # The parent commit's tree is never read, so no extra round trip.
        self.assertFalse(
            [url for url, _method, _body in http.calls if "/git/commits/" in url]
        )
        self.assertEqual(
            self._body_for(http, "/git/commits")["parents"], ["existing-commit-sha"]
        )
        self.assertEqual(
            self._body_for(http, "/git/refs/heads/main", method="PATCH"),
            {"sha": "next-commit-sha", "force": False},
        )
        self.assertEqual(
            next(url for url, method, _body in http.calls if method == "PATCH"),
            "https://api.github.com/repos/LegalAid/docassemble-HousingForms/git/refs/heads/main",
        )

    def test_publish_github_package_attributes_the_commit_to_the_weaver_user(self):
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def __init__(self):
                self.calls = []

            def request(self, url, method, headers=None, body=None):
                parsed_body = json.loads(body) if body else None
                self.calls.append((url, method, parsed_body))
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                return {"status": "201"}, b'{"ref": "refs/heads/main"}'

        http = FakeHttp()
        self._publish(http, builder)

        commit_body = self._body_for(http, "/git/commits")
        expected = {"name": "Ada", "email": "ada@example.com"}
        self.assertEqual(commit_body["author"], expected)
        self.assertEqual(commit_body["committer"], expected)

    def test_publish_github_package_reports_progress_for_every_file(self):
        """The Celery job surfaces this while the browser polls."""
        builder, _staging = self._fake_package_builder(
            filenames=("README.md", "setup.py")
        )

        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                return {"status": "201"}, b'{"ref": "refs/heads/main"}'

        reported = []
        self._publish(
            FakeHttp(),
            builder,
            on_progress=lambda message, percent: reported.append((message, percent)),
        )

        messages = [message for message, _percent in reported]
        self.assertIn("Uploading README.md (1 of 2).", messages)
        self.assertIn("Uploading setup.py (2 of 2).", messages)
        self.assertIn("Creating the commit.", messages)
        percents = [percent for _message, percent in reported]
        self.assertEqual(percents, sorted(percents))
        self.assertTrue(all(0 <= percent <= 100 for percent in percents))

    def test_publish_github_package_survives_a_failing_progress_hook(self):
        builder, _staging = self._fake_package_builder()

        class FakeHttp:
            def request(self, url, method, headers=None, body=None):
                if method == "GET":
                    return {"status": "404"}, b'{"message": "Not Found"}'
                if url.endswith("/git/blobs"):
                    return {"status": "201"}, b'{"sha": "blob-sha"}'
                if url.endswith("/git/trees"):
                    return {"status": "201"}, b'{"sha": "tree-sha"}'
                if url.endswith("/git/commits"):
                    return {"status": "201"}, b'{"sha": "commit-sha"}'
                return {"status": "201"}, b'{"ref": "refs/heads/main"}'

        def exploding_progress(message, percent):
            raise RuntimeError("Redis is down")

        result = self._publish(FakeHttp(), builder, on_progress=exploding_progress)

        self.assertEqual(result["sha"], "commit-sha")

    def test_publish_github_package_cleans_up_when_the_package_build_fails(self):
        staging_directories = []

        def exploding_make_package_dir(
            pkgname, info, author_info, directory=None, current_project="default"
        ):
            staging_directories.append(directory)
            (Path(directory) / "partial-copy.txt").write_text("x", encoding="utf-8")
            raise RuntimeError("disk full")

        with self.assertRaises(RuntimeError):
            self._publish(object(), exploding_make_package_dir)

        self.assertTrue(staging_directories)
        self.assertFalse(Path(staging_directories[0]).exists())


class RoutedGithubHttp:
    """Answer GitHub API requests from a URL-path table."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, url, method, headers=None, body=None):
        path = url.replace("https://api.github.com", "").split("?")[0]
        self.calls.append(path)
        if path not in self.routes:
            return {"status": "404"}, b'{"message": "Not Found"}'
        response, payload = self.routes[path]
        return dict(response), json.dumps(payload).encode()


class TestGithubWorkflowAccess(unittest.TestCase):
    def _access(self, routes, owners=("ada", "LegalAid")):
        http = RoutedGithubHttp(routes)
        return docassemble_compat.get_github_workflow_access(list(owners), http=http)

    @staticmethod
    def _installation(login, workflows=None, slug="da-weaver"):
        permissions = {"contents": "write", "metadata": "read"}
        if workflows:
            permissions["workflows"] = workflows
        return {
            "account": {"login": login},
            "app_slug": slug,
            "permissions": permissions,
            "html_url": f"https://github.com/settings/installations/{login}",
        }

    def test_oauth_token_with_workflow_scope_is_granted(self):
        result = self._access(
            {"/user": ({"status": "200", "x-oauth-scopes": "repo, workflow"}, {})}
        )
        self.assertEqual(result["token_type"], "oauth_app")
        self.assertEqual(
            {access["status"] for access in result["owners"].values()}, {"granted"}
        )

    def test_oauth_token_without_workflow_scope_asks_to_reconnect(self):
        result = self._access(
            {"/user": ({"status": "200", "x-oauth-scopes": "repo, read:org"}, {})}
        )
        access = result["owners"]["LegalAid"]
        self.assertEqual(access["status"], "missing_scope")
        self.assertEqual(access["action"], "reconnect")
        self.assertIn("Configure GitHub", access["message"])

    def test_github_app_reports_each_owner_separately(self):
        result = self._access(
            {
                "/user": ({"status": "200"}, {}),
                "/user/installations": (
                    {"status": "200"},
                    {"installations": [self._installation("ada", "write")]},
                ),
            },
            owners=("ada", "CourtForms"),
        )
        self.assertEqual(result["token_type"], "github_app")
        self.assertEqual(result["owners"]["ada"]["status"], "granted")
        missing = result["owners"]["CourtForms"]
        self.assertEqual(missing["status"], "app_not_installed")
        self.assertEqual(
            missing["url"], "https://github.com/apps/da-weaver/installations/new"
        )

    def test_github_app_distinguishes_unapproved_update_from_missing_permission(self):
        installations = {
            "installations": [
                self._installation("ada"),
                self._installation("LegalAid", "read"),
            ]
        }
        for app_permissions, expected, action in (
            ({"workflows": "write"}, "app_pending_approval", "approve"),
            ({"contents": "write"}, "app_missing_permission", "admin"),
        ):
            with self.subTest(expected=expected):
                http = RoutedGithubHttp(
                    {
                        "/user": ({"status": "200", "x-oauth-scopes": ""}, {}),
                        "/user/installations": ({"status": "200"}, installations),
                        "/apps/da-weaver": (
                            {"status": "200"},
                            {"permissions": app_permissions},
                        ),
                    }
                )
                result = docassemble_compat.get_github_workflow_access(
                    ["ada", "LegalAid"], http=http
                )
                for owner in ("ada", "LegalAid"):
                    self.assertEqual(result["owners"][owner]["status"], expected)
                    self.assertEqual(result["owners"][owner]["action"], action)
                # The App's own permissions are looked up once, not per owner.
                self.assertEqual(http.calls.count("/apps/da-weaver"), 1)
                self.assertEqual(
                    result["owners"]["LegalAid"]["url"],
                    (
                        "https://github.com/settings/installations/LegalAid"
                        if action == "approve"
                        else ""
                    ),
                )

    def test_unreadable_connection_is_unknown_rather_than_an_error(self):
        result = self._access({})
        self.assertEqual(result["token_type"], "unknown")
        self.assertEqual(
            {access["status"] for access in result["owners"].values()}, {"unknown"}
        )

    def test_rejected_publish_explains_the_missing_scope(self):
        http = RoutedGithubHttp(
            {"/user": ({"status": "200", "x-oauth-scopes": "repo"}, {})}
        )
        access = docassemble_compat._diagnose_workflow_rejection(http, "LegalAid")
        self.assertEqual(access["status"], "missing_scope")
        granted = RoutedGithubHttp(
            {"/user": ({"status": "200", "x-oauth-scopes": "repo, workflow"}, {})}
        )
        # With the permission in place the rejection has another cause, so the
        # generic advice is kept rather than a wrong diagnosis.
        self.assertEqual(
            docassemble_compat._diagnose_workflow_rejection(granted, "LegalAid")[
                "status"
            ],
            "unknown",
        )


class TestDocassembleSourceCompatibility(unittest.TestCase):
    def test_private_webapp_imports_are_isolated_to_compatibility_module(self):
        package_dir = Path(__file__).resolve().parent
        violations = []
        for path in package_dir.glob("*.py"):
            if path.name == "docassemble_compat.py" or path.name.startswith("test_"):
                continue
            for line_number, line in enumerate(path.read_text().splitlines(), start=1):
                if (
                    "from docassemble.webapp" in line
                    or "import docassemble.webapp" in line
                ):
                    violations.append(f"{path.name}:{line_number}: {line.strip()}")
        self.assertEqual(violations, [], "\n".join(violations))

    def test_19_and_110_session_contracts_when_checkout_available(self):
        repo_dir = Path(__file__).resolve().parents[2]
        checkout = Path(
            os.environ.get(
                "DOCASSEMBLE_SOURCE_CHECKOUT", str(repo_dir.parent / "docassemble")
            )
        )
        if not (checkout / ".git").is_dir():
            self.skipTest("Set DOCASSEMBLE_SOURCE_CHECKOUT to verify upstream APIs")

        functions_path = "docassemble_base/docassemble/base/functions.py"
        expected_signatures = (
            "def create_session(yaml_filename, secret=None, url_args=None):",
            "def get_session_variables(yaml_filename, session_id, secret=None, simplify=True):",
            "def set_session_variables(yaml_filename, session_id, variables, secret=None, question_name=None, overwrite=False, process_objects=False, delete=None):",
            "def run_action_in_session(yaml_filename, session_id, action, arguments=None, secret=None, persistent=False, overwrite=False, read_only=False):",
            "def get_question_data(yaml_filename, session_id, secret=None):",
            "def go_back_in_session(yaml_filename, session_id, secret=None):",
        )
        for ref in ("v1.9.0", "v1.9.13", "v1.10.0", "v1.10.7"):
            result = subprocess.run(
                ["git", "-C", str(checkout), "show", f"{ref}:{functions_path}"],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, f"{ref}: {result.stderr}")
            for signature in expected_signatures:
                self.assertIn(signature, result.stdout, f"{ref}: {signature}")

        hooks_result = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "show",
                "v1.10.7:docassemble_base/docassemble/base/hooks.py",
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(hooks_result.returncode, 0, hooks_result.stderr)
        self.assertIn("def server_run_action_in_session(**kwargs)", hooks_result.stdout)

        context_locations = {
            "v1.9.13": "docassemble_webapp/docassemble/webapp/worker_common.py",
            "v1.10.7": "docassemble_webapp/docassemble/webapp/tasks/context.py",
        }
        for ref, context_path in context_locations.items():
            result = subprocess.run(
                ["git", "-C", str(checkout), "show", f"{ref}:{context_path}"],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, f"{ref}: {result.stderr}")
            self.assertIn("def bg_context()", result.stdout)

        webapp_symbols = {
            "v1.9.13": (
                ("app_object.py", "app, csrf = create_app()"),
                ("server.py", "from docassemble.webapp.daredis import r"),
                ("server.py", "def api_verify("),
            ),
            "v1.10.7": (
                ("app_object.py", "flaskapp = Flask(__name__)"),
                ("extensions.py", "csrf = CSRFProtect()"),
                ("daredis.py", "r = redis."),
                ("api/helpers.py", "def api_verify("),
                ("worker_common.py", "celery_app as workerapp"),
            ),
        }
        for ref, expectations in webapp_symbols.items():
            for module_path, snippet in expectations:
                result = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(checkout),
                        "show",
                        f"{ref}:docassemble_webapp/docassemble/webapp/{module_path}",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, f"{ref}: {result.stderr}")
                self.assertIn(snippet, result.stdout, f"{ref}:{module_path}")

        github_publishers = {
            "v1.9.13": (
                "server.py",
                "@app.route('/createplaygroundpackage'",
            ),
            "v1.10.7": (
                "develop/views.py",
                "@develop_bp.route('/createplaygroundpackage'",
            ),
        }
        for ref, (module_path, route_snippet) in github_publishers.items():
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(checkout),
                    "show",
                    f"{ref}:docassemble_webapp/docassemble/webapp/{module_path}",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, f"{ref}: {result.stderr}")
            self.assertIn(route_snippet, result.stdout, f"{ref}:{module_path}")
            self.assertIn("def create_playground_package():", result.stdout)
            self.assertIn("da:using_github:userid:", result.stdout)


if __name__ == "__main__":
    unittest.main()
