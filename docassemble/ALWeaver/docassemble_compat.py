"""Weaver-owned compatibility boundary for Docassemble 1.9.x and 1.10.x."""

from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager, nullcontext
from copy import copy
from dataclasses import dataclass, field
import base64
import importlib
import importlib.metadata
import io
import json
import os
import posixpath
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import tarfile
import pathlib
import threading
import time
import zipfile
from typing import (
    IO,
    Any,
    Callable,
    Collection,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import quote, urlparse

from flask import Response, jsonify, session, url_for


class DocassembleCompatibilityError(RuntimeError):
    """Raised when the installed Docassemble lacks a required capability."""


class GithubCredentialError(DocassembleCompatibilityError):
    """Raised when Docassemble's stored GitHub OAuth credential is unusable."""


# GitHub answers 404 for a missing ref, but 409 ("Git Repository is empty") for
# every git-data read against a repository that has no commits yet — which is
# exactly the repository Weaver just created for a first publish.  Both mean
# "there is nothing to build on", not "something went wrong".
_GITHUB_NO_SUCH_REF_STATUSES = frozenset({404, 409})


def _github_ref_is_missing(status: int, response_body: Any) -> bool:
    """Recognize GitHub's 422 response for an unknown commit/ref name.

    The REST ``commits/{ref}`` endpoint returns 422 (rather than 404) when a
    repository exists but the requested branch does not. Keep the check
    narrow: other validation errors must remain actionable errors.
    """
    if status in _GITHUB_NO_SUCH_REF_STATUSES:
        return True
    if status != 422 or not isinstance(response_body, dict):
        return False
    message = str(response_body.get("message") or "").strip()
    return message.startswith("No commit found for SHA:")


@dataclass(frozen=True)
class DocassembleCapabilities:
    version: str
    has_pluggy_hooks: bool
    supports_read_only_actions: bool
    supports_raw_action_result: bool
    supports_session_question_data: bool


@dataclass(frozen=True)
class TargetSession:
    yaml_filename: str
    session_id: str
    secret: Optional[str] = field(default=None, repr=False)


@dataclass(frozen=True)
class TargetActionResult:
    status: str
    data: Any = None
    warnings: List[str] = field(default_factory=list)
    raw: Any = field(default=None, repr=False, compare=False)


def initialize_interview_context() -> None:
    """Install Docassemble's normal request context for server-side sessions.

    1.10.x moved ``this_thread`` into ``docassemble.base.thread_context`` and
    ``current_info`` into ``docassemble.webapp.utils.helpers``; neither module
    exists on 1.9.x, where the same objects live on ``docassemble.base.functions``
    and ``docassemble.webapp.server`` respectively. Without this fallback,
    ``this_thread.current_info`` is silently never populated on a 1.9.x
    server, and Docassemble's own session-creation code (which reads
    ``this_thread.current_info['user']['device_id']`` unconditionally) fails
    in ways that surface as unrelated-looking interview parse errors.
    """
    try:
        from flask import request
        from flask_login import current_user

        this_thread = _first_webapp_attr(
            (
                ("docassemble.base.thread_context", "this_thread"),
                ("docassemble.base.functions", "this_thread"),
            ),
            "its per-thread request context",
        )
        current_info = _first_webapp_attr(
            (
                ("docassemble.webapp.utils.helpers", "current_info"),
                ("docassemble.webapp.server", "current_info"),
            ),
            "its current_info context builder",
        )

        user_id = getattr(current_user, "id", None)
        device_id = request.cookies.get("ds") or "alweaver-runtime"
        this_thread.current_info = current_info(
            yaml=None,
            req=request,
            secret=None,
            device_id=device_id,
            session_uid=str(user_id or "alweaver-runtime"),
        )
    except (Exception, SystemExit):
        # The downstream Docassemble call provides the authoritative error if
        # this compatibility setup is unavailable on an older release. A
        # server with no config file (e.g. this test suite) makes importing
        # ``docassemble.webapp.server`` call ``sys.exit(1)``, which is a
        # ``SystemExit`` rather than an ``Exception`` and must be caught here
        # too so it does not escape as a fatal error.
        return


_CUSTOM_DATATYPES_LOADED = False
_CUSTOM_DATATYPES_LOCK = threading.Lock()


def _custom_datatype_roots() -> List[pathlib.Path]:
    """The ``docassemble`` package trees to search for custom datatypes.

    Docassemble installs every package — including the copies it makes of each
    developer's Playground modules at startup — under one directory, so walking
    that covers exactly what its own ``import_necessary`` covers.  The
    ``sys.path`` fallback is for processes that never loaded the webapp
    configuration and therefore cannot say where that directory is.
    """
    directory = full_package_directory()
    if directory:
        return [pathlib.Path(directory) / "docassemble"]
    return [pathlib.Path(root) / "docassemble" for root in sys.path]


def _load_custom_datatypes() -> None:
    """Register installed Docassemble custom datatypes, if startup did not.

    Docassemble registers ``CustomDataType`` subclasses as a side effect of
    importing the modules that define them, which its ``import_necessary`` does
    for every installed package when a web or Celery process boots.  A process
    where that did not happen renders custom fields as plain text and can fail
    to assemble a screen that depends on one, so this repeats the same narrowly
    scoped discovery as a fallback; unlike ``import_necessary`` it never
    imports arbitrary endpoint modules.

    Docassemble having any custom datatype registered means its own startup
    import already ran, so the scan never happens on a healthy server.
    """
    global _CUSTOM_DATATYPES_LOADED
    if _CUSTOM_DATATYPES_LOADED:
        return
    # Without this lock two first requests in a threaded worker would both run
    # the filesystem walk below.
    with _CUSTOM_DATATYPES_LOCK:
        if _CUSTOM_DATATYPES_LOADED:
            return
        try:
            already_registered = bool(_base_functions().custom_types)
        except Exception:
            already_registered = False
        if not already_registered:
            _import_custom_datatype_modules()
        _CUSTOM_DATATYPES_LOADED = True


def _import_custom_datatype_modules() -> None:
    for package_root in _custom_datatype_roots():
        if not package_root.is_dir():
            continue
        for source in package_root.glob("*/**/*.py"):
            try:
                text = source.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if "class " not in text or "(CustomDataType" not in text:
                continue
            relative = source.relative_to(package_root).with_suffix("")
            module_name = "docassemble." + ".".join(relative.parts)
            try:
                importlib.import_module(module_name)
            except Exception:
                continue


@contextmanager
def _runtime_context():
    """Provide the thread-local globals Docassemble expects for API calls.

    ``docassemble.base.thread_context`` (with its per-call ``global_context``
    reset) is a 1.10.x addition. 1.9.x has no equivalent module: its
    ``this_thread`` is a plain ``threading.local()`` on
    ``docassemble.base.functions`` that already isolates state per worker
    thread, so there is nothing else to reset here.
    """
    try:
        from docassemble.base.thread_context import empty_globals, global_context
    except ImportError:
        context_manager = nullcontext()
    else:
        context_manager = global_context(empty_globals())

    with context_manager:
        initialize_interview_context()
        _load_custom_datatypes()
        yield


def _base_functions() -> Any:
    return importlib.import_module("docassemble.base.functions")


def _docx_jinja_module() -> Any:
    """Return the module that owns Docassemble's DOCX Jinja integration."""
    try:
        module = importlib.import_module("docassemble.base.jinja")
    except ImportError:
        module = importlib.import_module("docassemble.base.parse")
    if not all(
        hasattr(module, name)
        for name in ("DAEnvironment", "DAExtension", "registered_jinja_filters")
    ):
        raise DocassembleCompatibilityError(
            "This Docassemble installation does not expose its DOCX Jinja environment"
        )
    return module


def create_docx_jinja_environment(*, undefined: Any) -> Any:
    """Create Docassemble's DOCX Jinja environment across 1.9.x and 1.10.x."""
    module = _docx_jinja_module()
    environment = module.DAEnvironment(
        undefined=undefined,
        extensions=[module.DAExtension],
    )
    environment.filters.update(module.registered_jinja_filters)
    builtin_filters = getattr(module, "builtin_jinja_filters", None)
    if builtin_filters is None:
        get_builtin_filters = getattr(module, "get_builtin_jinja_filters", None)
        if not callable(get_builtin_filters):
            raise DocassembleCompatibilityError(
                "This Docassemble installation does not expose its DOCX Jinja filters"
            )
        builtin_filters = get_builtin_filters()
    environment.filters.update(builtin_filters)
    return environment


def _first_webapp_attr(candidates: Sequence[Tuple[str, str]], capability: str) -> Any:
    """Return the first attribute that exists among (module, attribute) candidates.

    Private webapp modules are imported only inside this compatibility boundary.

    Docassemble 1.10.x moved several webapp internals out of
    ``docassemble.webapp.server`` and ``docassemble.webapp.app_object``, so each
    capability has to be looked up in more than one place. Modules that are
    already imported are preferred, so that probing for a capability never
    triggers the import of a heavyweight webapp module that this process does
    not otherwise use.
    """
    for module_name, attribute in candidates:
        module = sys.modules.get(module_name)
        value = getattr(module, attribute, None) if module is not None else None
        if value is not None:
            return value
    for module_name, attribute in candidates:
        if module_name in sys.modules:
            continue
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        value = getattr(module, attribute, None)
        if value is not None:
            return value
    raise DocassembleCompatibilityError(
        f"This Docassemble installation does not expose {capability}"
    )


def _docassemble_version() -> str:
    try:
        return importlib.metadata.version("docassemble.base")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def _pluggy_action_hook() -> Any:
    try:
        hooks = importlib.import_module("docassemble.base.hooks")
    except ImportError:
        return None
    hook = getattr(hooks, "server_run_action_in_session", None)
    return hook if callable(hook) else None


def _legacy_raw_action() -> Any:
    functions = _base_functions()
    server = getattr(functions, "server", None)
    action = getattr(server, "run_action_in_session", None)
    return action if callable(action) else None


def get_capabilities() -> DocassembleCapabilities:
    functions = _base_functions()
    pluggy_hook = _pluggy_action_hook()
    legacy_action = _legacy_raw_action()
    return DocassembleCapabilities(
        version=_docassemble_version(),
        has_pluggy_hooks=pluggy_hook is not None,
        supports_read_only_actions=callable(
            getattr(functions, "run_action_in_session", None)
        ),
        supports_raw_action_result=pluggy_hook is not None or legacy_action is not None,
        supports_session_question_data=callable(
            getattr(functions, "get_question_data", None)
        ),
    )


def create_target_session(
    yaml_filename: str,
    *,
    secret: Optional[str] = None,
    url_args: Optional[Dict[str, Any]] = None,
) -> TargetSession:
    if secret is None:
        # Docassemble encrypts a new session whether or not a secret was
        # supplied, generating its own and discarding it, which would leave the
        # session unreadable.  Generate one Weaver can keep instead.  Callers
        # that want the developer's browser to be able to open the session must
        # pass that browser's own key; see ``_browser_session_secret``.
        from docassemble.base.generate_key import random_string

        secret = random_string(16)
    with _runtime_context():
        session_id = _base_functions().create_session(
            yaml_filename, secret=secret, url_args=url_args
        )
    return TargetSession(
        yaml_filename=yaml_filename,
        session_id=str(session_id),
        secret=secret,
    )


def get_target_variables(
    target: TargetSession, *, simplify: bool = True
) -> Dict[str, Any]:
    with _runtime_context():
        result = _base_functions().get_session_variables(
            target.yaml_filename,
            target.session_id,
            secret=target.secret,
            simplify=simplify,
        )
    if not isinstance(result, dict):
        raise DocassembleCompatibilityError(
            "Docassemble returned a non-dictionary session variable result"
        )
    return result


def get_target_session_revision(target: TargetSession) -> Optional[Tuple[int, Any]]:
    """Read the answer-history revision without decrypting or assembling a session.

    Docassemble overwrites the latest row for observations and adds/removes rows
    when answers advance or go back. Its modtime alone also changes on reads.
    """
    from sqlalchemy import select

    db = _first_webapp_attr(
        (
            ("docassemble.webapp.extensions", "db"),
            ("docassemble.webapp.db_object", "db"),
        ),
        "its database",
    )
    model = _first_webapp_attr(
        (
            ("docassemble.webapp.interview.models", "UserDict"),
            ("docassemble.webapp.core.models", "UserDict"),
            ("docassemble.webapp.users.models", "UserDict"),
        ),
        "its interview history model",
    )
    row = db.session.execute(
        select(model.indexno, model.modtime)
        .where(model.key == target.session_id, model.filename == target.yaml_filename)
        .order_by(model.indexno.desc())
        .limit(1)
    ).first()
    return (int(row[0]), row[1]) if row is not None else None


def delete_target_session(target: TargetSession, owner_user_id: int) -> None:
    """Delete one Weaver-owned interview using Docassemble's normal cleanup.

    The caller must validate its server-owned record before using this privileged
    operation. No interview data or encryption key is needed for deletion.
    """
    # 1.9 keeps these helpers only in webapp.server. Importing that from the
    # Celery worker initializes the interview server and copies Playground
    # modules, the race behind #1086, so use it only when already loaded.
    server = (
        ("docassemble.webapp.server",)
        if "docassemble.webapp.server" in sys.modules
        else ()
    )
    try:
        delete_interview = _first_webapp_attr(
            (("docassemble.webapp.interview.helpers", "user_interviews"),)
            + tuple((module, "user_interviews") for module in server),
            "its interview deletion helper",
        )
        obtain_lock = _first_webapp_attr(
            (("docassemble.webapp.lock", "obtain_lock"),)
            + tuple((module, "obtain_lock") for module in server),
            "its interview lock",
        )
        release_lock = _first_webapp_attr(
            (("docassemble.webapp.lock", "release_lock"),)
            + tuple((module, "release_lock") for module in server),
            "its interview unlock",
        )
    except DocassembleCompatibilityError:
        _delete_target_session_without_server(target, owner_user_id)
        return
    obtain_lock(target.session_id, target.yaml_filename)
    try:
        delete_interview(
            action="delete",
            filename=target.yaml_filename,
            session=target.session_id,
            user_id=owner_user_id,
            delete_shared=True,
            admin=True,
        )
    finally:
        release_lock(target.session_id, target.yaml_filename)


def _delete_target_session_without_server(
    target: TargetSession, owner_user_id: int
) -> None:
    """1.9's ``user_interviews(action="delete", delete_shared=True)`` without
    importing ``webapp.server``.

    That call expires the session's Redis keys (``manual_checkout``) and then
    calls ``backend.reset_user_dict(force=True)``, which deletes the answers,
    uploads and keys of every user. The lock matches ``server.obtain_lock``.
    """
    from docassemble.base.config import daconfig

    # 1.9-only module, absent from 1.10 installations.
    reset_user_dict = importlib.import_module(
        "docassemble.webapp.backend"
    ).reset_user_dict
    from docassemble.webapp.daredis import r

    lock_key = f"da:lock:{target.session_id}:{target.yaml_filename}"
    lock_timeout = int(daconfig.get("concurrency lock timeout", 4))
    for _attempt in range(lock_timeout * 3):
        if not r.get(lock_key):
            break
        time.sleep(1.0)
    # Like Docassemble, take over a lock that outlived the wait as deadlocked.
    r.set(lock_key, 1, ex=lock_timeout)
    try:
        endpart = (
            f":uid:{target.session_id}:i:{target.yaml_filename}"
            f":userid:{owner_user_id}"
        )
        pipe = r.pipeline()
        for prefix in ("session", "html", "interviewsession", "ready", "block"):
            pipe.expire("da:" + prefix + endpart, 12)
        pipe.execute()
        reset_user_dict(
            target.session_id,
            target.yaml_filename,
            user_id=owner_user_id,
            force=True,
        )
    finally:
        r.delete(lock_key)


def set_target_variables(
    target: TargetSession,
    variables: Dict[str, Any],
    *,
    delete: Optional[List[str]] = None,
    overwrite: bool = False,
    process_objects: bool = False,
) -> None:
    with _runtime_context():
        _base_functions().set_session_variables(
            target.yaml_filename,
            target.session_id,
            variables,
            secret=target.secret,
            delete=delete,
            overwrite=overwrite,
            process_objects=process_objects,
        )


def get_target_question(target: TargetSession) -> Dict[str, Any]:
    with _runtime_context():
        result = _base_functions().get_question_data(
            target.yaml_filename, target.session_id, secret=target.secret
        )
    if not isinstance(result, dict):
        raise DocassembleCompatibilityError(
            "Docassemble returned a non-dictionary question result"
        )
    return result


def go_back_target_session(target: TargetSession) -> Any:
    with _runtime_context():
        return _base_functions().go_back_in_session(
            target.yaml_filename, target.session_id, secret=target.secret
        )


def run_target_action(
    target: TargetSession,
    action: str,
    *,
    arguments: Optional[Dict[str, Any]] = None,
    read_only: bool = True,
) -> None:
    with _runtime_context():
        _base_functions().run_action_in_session(
            target.yaml_filename,
            target.session_id,
            action,
            arguments=arguments or {},
            secret=target.secret,
            read_only=read_only,
        )


def _normalize_raw_action_result(result: Any) -> TargetActionResult:
    if isinstance(result, TargetActionResult):
        return result
    if isinstance(result, dict):
        status = str(result.get("status") or "success")
        if status != "success":
            raise DocassembleCompatibilityError(
                str(result.get("message") or "Docassemble action failed")
            )
        warnings_value = result.get("warnings") or []
        if isinstance(warnings_value, str):
            warnings = [warnings_value]
        else:
            warnings = [str(item) for item in warnings_value]
        data = result.get("data")
        if data is None:
            remaining = {
                key: value
                for key, value in result.items()
                if key not in {"status", "warnings", "message"}
            }
            data = remaining or None
        return TargetActionResult(
            status="success", data=data, warnings=warnings, raw=result
        )
    return TargetActionResult(status="success", data=result, raw=result)


def run_target_action_raw(
    target: TargetSession,
    action: str,
    *,
    arguments: Optional[Dict[str, Any]] = None,
    read_only: bool = True,
) -> TargetActionResult:
    kwargs = {
        "i": target.yaml_filename,
        "session": target.session_id,
        "secret": target.secret,
        "action": action,
        "persistent": False,
        "overwrite": False,
        "read_only": read_only,
        "arguments": arguments or {},
    }
    raw_action = _pluggy_action_hook() or _legacy_raw_action()
    if raw_action is None:
        raise DocassembleCompatibilityError(
            "This Docassemble installation does not expose raw session actions"
        )
    with _runtime_context():
        return _normalize_raw_action_result(raw_action(**kwargs))


def get_flask_app() -> Any:
    return _first_webapp_attr(
        (
            ("docassemble.webapp.app_object", "app"),
            ("docassemble.webapp.app_object", "flaskapp"),
            ("docassemble.webapp.flask_app", "flaskapp"),
            ("docassemble.webapp.server", "app"),
        ),
        "its Flask application",
    )


def get_csrf() -> Any:
    return _first_webapp_attr(
        (
            ("docassemble.webapp.app_object", "csrf"),
            ("docassemble.webapp.extensions", "csrf"),
        ),
        "its CSRF protection",
    )


def get_redis_client() -> Any:
    return _first_webapp_attr(
        (
            ("docassemble.webapp.daredis", "r"),
            ("docassemble.webapp.server", "r"),
        ),
        "its Redis client",
    )


def get_api_verify() -> Any:
    return _first_webapp_attr(
        (
            ("docassemble.webapp.api.helpers", "api_verify"),
            ("docassemble.webapp.server", "api_verify"),
        ),
        "its API authentication",
    )


def get_worker_app() -> Any:
    return _first_webapp_attr(
        (
            ("docassemble.webapp.worker_common", "workerapp"),
            ("docassemble.webapp.tasks.common", "celery_app"),
        ),
        "its Celery worker application",
    )


def background_context() -> AbstractContextManager[Any]:
    context_factory = _first_webapp_attr(
        (
            ("docassemble.webapp.worker_common", "bg_context"),
            ("docassemble.webapp.tasks.context", "bg_context"),
        ),
        "its background task context",
    )
    return context_factory()


@contextmanager
def github_publish_context():
    """Provide Flask context without initializing the interview server.

    On 1.9, native ``bg_context`` imports webapp.server and copies/scans all
    Playground modules. Concurrent worker startups can lose a file during that
    scan, leaving Flask initialized but the server import incomplete. The next
    task retries it and fails registering ``flask_user`` a second time (#1086).

    GitHub publishing uses explicit user IDs, Redis credentials, and SavedFile;
    it needs neither interview execution nor request preprocessing. Use the
    existing application and leave server initialization to Docassemble.
    """
    from docassemble.base.config import daconfig

    try:
        from docassemble.base.thread_context import empty_globals, global_context
    except ImportError:
        # 1.9 uses threading.local; 1.10 replaced this reset with a context.
        _base_functions().reset_local_variables()
        context = nullcontext()
    else:
        context = global_context(empty_globals())
    app = get_flask_app()
    url_root = daconfig.get("url root", "http://localhost") + daconfig.get("root", "/")
    with context, app.app_context(), app.test_request_context(
        base_url=url_root, path="/interview"
    ):
        yield


def _optional_webapp_attr(candidates: Sequence[Tuple[str, str]]) -> Any:
    """Like :func:`_first_webapp_attr` but returns ``None`` instead of raising.

    Used for the restart machinery, which an installation is allowed not to
    have: a server with restarting disabled should degrade to an explanation,
    not a 500.
    """
    try:
        return _first_webapp_attr(candidates, "this capability")
    except BaseException:  # pylint: disable=broad-except
        # Importing a webapp module can do more than fail: reading the server
        # configuration calls sys.exit when there is no config file. An
        # optional capability must not take the caller down with it.
        return None


def runtime_cleanup_context() -> AbstractContextManager[Any]:
    """Provide explicit-owner Flask context without interview-server startup.

    Cleanup reads metadata and deletes a known session by ID, so it uses the
    same lightweight context as publishing. Native 1.9 bg_context initializes
    the interview server and needlessly recopies Playground modules on checks;
    :func:`delete_target_session` likewise avoids importing it on 1.9.
    """
    return github_publish_context()


def cloud_object() -> Any:
    """The cloud storage handle Docassemble uses for shared config files.

    1.10.x exposes ``cloud`` from ``docassemble.webapp.cloud.utils``; 1.9.x
    keeps it in ``docassemble.webapp.backend``.  Returns ``None`` when cloud
    storage is not configured.
    """
    return _optional_webapp_attr(
        (
            ("docassemble.webapp.cloud.utils", "cloud"),
            ("docassemble.webapp.backend", "cloud"),
        )
    )


def full_package_directory() -> Optional[str]:
    """The site-packages root Docassemble installs packages into.

    1.9.x computes it in ``webapp.server``; 1.10.x moved it to
    ``webapp.config``.
    """
    value = _optional_webapp_attr(
        (
            ("docassemble.webapp.config", "FULL_PACKAGE_DIRECTORY"),
            ("docassemble.webapp.server", "FULL_PACKAGE_DIRECTORY"),
        )
    )
    return str(value) if value else None


def server_start_time() -> float:
    """When the process serving this request booted.

    Read out of the already-imported module where possible. Importing
    ``docassemble.base.config`` has the side effect of loading the server
    configuration, which calls ``sys.exit`` when there is no config file — fine
    inside a real server, fatal anywhere else.
    """
    module = sys.modules.get("docassemble.base.config")
    if module is None:
        try:
            module = importlib.import_module("docassemble.base.config")
        except BaseException:  # pylint: disable=broad-except
            return 0.0
    try:
        return float(getattr(module, "START_TIME", 0.0))
    except (TypeError, ValueError):
        return 0.0


def reset_process_is_running() -> bool:
    """Whether supervisor's ``reset`` program is still working."""
    func = _optional_webapp_attr(
        (
            ("docassemble.webapp.utils.helpers", "reset_process_running"),
            ("docassemble.webapp.server", "reset_process_running"),
        )
    )
    if not callable(func):
        return False
    try:
        return bool(func())
    except Exception:
        return False


def restart_docassemble() -> None:
    """Restart every Docassemble process, the way ``/restart_ajax`` does.

    1.9.x defines ``restart_all`` in ``webapp.server``; 1.10.x moved it to
    ``webapp.main.helpers``. It clears the cached interview sources, restarts
    the other hosts, and then restarts this one, which is why the caller must
    have already written its polling record before calling this.
    """
    func = _optional_webapp_attr(
        (
            ("docassemble.webapp.main.helpers", "restart_all"),
            ("docassemble.webapp.server", "restart_all"),
        )
    )
    if not callable(func):
        raise DocassembleCompatibilityError(
            "This Docassemble installation does not expose a way to restart"
        )
    func()


def bump_interview_source_index(yaml_filename: str) -> None:
    """Invalidate every worker's cached parse of one interview.

    ``interview_cache`` validates its per-process cache against the Redis
    counter ``da:interviewsource:<path>``, so without this bump a worker that
    has already parsed the file keeps serving the old questions. Docassemble
    does it for ``/interview`` requests carrying ``cache=0``; anything else
    that starts a session against freshly edited YAML has to do it itself.
    """
    try:
        import docassemble.base.parse  # type: ignore

        docassemble.base.parse.interview_source_from_string(
            yaml_filename
        ).update_index()
    except Exception:
        # A stale parse is a much smaller problem than a failed session start.
        pass


def create_saved_file(*args: Any, **kwargs: Any) -> Any:
    saved_file = _first_webapp_attr(
        (
            ("docassemble.webapp.files", "SavedFile"),
            ("docassemble.webapp.files.savedfile", "SavedFile"),
        ),
        "its saved file storage",
    )
    return saved_file(*args, **kwargs)


def create_playground(*args: Any, **kwargs: Any) -> Any:
    playground = _first_webapp_attr(
        (("docassemble.webapp.playground", "Playground"),),
        "its playground storage",
    )
    return playground(*args, **kwargs)


def _first_endpoint_url(candidates: Sequence[str], **values: Any) -> Optional[str]:
    """Resolve a native Docassemble endpoint across the 1.9/1.10 split."""
    for endpoint in candidates:
        try:
            return str(url_for(endpoint, **values))
        except Exception:
            continue
    return None


def get_native_github_integration(user_id: int) -> Dict[str, Any]:
    """Describe Docassemble's built-in GitHub integration for one user.

    Docassemble 1.10 moved the developer views onto the ``develop`` blueprint;
    1.9 registered the same views as bare Flask endpoints.  Redis remains the
    authoritative source for whether this user enabled the native integration.
    """
    flask_app = get_flask_app()
    enabled = bool(flask_app.config.get("USE_GITHUB"))
    configure_url = _first_endpoint_url(
        (
            "develop.github_menu",
            "github_menu",
        )
    )
    connected = False
    organizations_enabled = False
    if enabled:
        try:
            raw_settings = get_redis_client().get(
                f"da:using_github:userid:{int(user_id)}"
            )
            connected = raw_settings is not None
            if raw_settings is not None:
                decoded_settings = (
                    raw_settings.decode()
                    if isinstance(raw_settings, bytes)
                    else str(raw_settings)
                )
                if decoded_settings == "1":
                    organizations_enabled = True
                else:
                    settings = json.loads(decoded_settings)
                    organizations_enabled = bool(settings.get("orgs"))
        except Exception:
            connected = False
            organizations_enabled = False
    return {
        "enabled": enabled,
        "connected": connected,
        "organizations_enabled": organizations_enabled,
        "configure_url": configure_url,
    }


def list_playground_users() -> List[Dict[str, Any]]:
    """Use Docassemble's active admin/developer and disabled-account filters."""
    getter = _first_webapp_attr(
        (
            ("docassemble.webapp.develop.views", "get_list_of_playgrounds"),
            ("docassemble.webapp.server", "get_list_of_playgrounds"),
        ),
        "its Playground user list",
    )
    # Older releases can return a user twice when they have both roles.
    return list({int(user["id"]): dict(user) for user in getter()}.values())


def select_playground_user(user_id: int) -> None:
    """Share the native Playground selection and reset its file navigation."""
    clear = _first_webapp_attr(
        (
            ("docassemble.webapp.develop.views", "clear_current_playground_info"),
            ("docassemble.webapp.server", "clear_current_playground_info"),
        ),
        "its Playground navigation reset",
    )
    setter = _first_webapp_attr(
        (
            ("docassemble.webapp.develop.helpers", "set_playground_user"),
            ("docassemble.webapp.server", "set_playground_user"),
        ),
        "its Playground user selection",
    )
    clear()
    setter(user_id)


def _github_authorized_http(*, user_id: Optional[int] = None) -> Any:
    """Return Docassemble's authorized GitHub HTTP client.

    Request handlers can use Docassemble's request-scoped credential storage.
    Celery workers cannot: that storage derives its Redis key from
    ``flask_login.current_user``, which is anonymous outside a request.  When
    the caller supplies ``user_id``, read the same per-user Redis record
    explicitly so background publishing authorizes as the user who queued it.
    """
    try:
        if user_id is None:
            storage_class = _first_webapp_attr(
                (
                    (
                        "docassemble.webapp.utils.redis_cred_storage",
                        "RedisCredStorage",
                    ),
                    ("docassemble.webapp.server", "RedisCredStorage"),
                ),
                "its GitHub OAuth credential storage",
            )
            credentials = storage_class(oauth_app="github").get()
        else:
            raw_credentials = get_redis_client().get(f"da:github:userid:{int(user_id)}")
            if raw_credentials is None:
                credentials = None
            else:
                serialized_credentials = (
                    raw_credentials.decode("utf-8")
                    if isinstance(raw_credentials, bytes)
                    else str(raw_credentials)
                )
                oauth_client = importlib.import_module("oauth2client.client")
                credentials = oauth_client.Credentials.new_from_json(
                    serialized_credentials
                )
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        # Some Docassemble versions let JSONDecodeError escape when the
        # Redis credential record is empty or stale.  That is an expired
        # connection, not a malformed editor request.
        raise GithubCredentialError(
            "The GitHub connection could not be read; reconnect it in Docassemble"
        ) from exc
    if not credentials or getattr(credentials, "invalid", False):
        raise GithubCredentialError(
            "The GitHub connection has expired; reconnect it in Docassemble"
        )
    httplib2 = importlib.import_module("httplib2")
    if getattr(credentials, "access_token_expired", False):
        credentials = _refresh_github_credentials(
            credentials, httplib2.Http(), user_id=user_id
        )
    return credentials.authorize(httplib2.Http())


def _refresh_github_credentials(
    credentials: Any, http: Any, *, user_id: Optional[int]
) -> Any:
    """Renew an expiring GitHub token and store it where Docassemble keeps it.

    GitHub Apps issue user tokens that last eight hours, with a refresh token.
    oauth2client can refresh them, but GitHub answers form-encoded unless the
    request asks for JSON, so oauth2client's own refresh always fails with a
    JSON parse error and the connection dies after eight hours.

    A refresh token works once, and opening the GitHub dialog alone makes two
    requests.  The renewal therefore holds a per-user Redis lock and re-reads
    the stored credential inside it, so a request that waited uses the token
    the first one saved instead of spending the retired refresh token.
    Returns the credentials to authorize with.
    """
    if user_id is None:
        from flask_login import current_user

        user_id = getattr(current_user, "id", None)
    if user_id is None:
        raise GithubCredentialError(
            "The GitHub connection has expired; reconnect it in Docassemble"
        )
    redis = get_redis_client()
    key = f"da:github:userid:{int(user_id)}"
    lock_key = f"da:github:weaver-refresh-lock:userid:{int(user_id)}"
    lock_token = secrets.token_hex(16)
    deadline = time.monotonic() + 15
    while not redis.set(lock_key, lock_token, nx=True, ex=30):
        if time.monotonic() > deadline:
            raise GithubCredentialError(
                "Another request is renewing the GitHub connection; try again"
            )
        time.sleep(0.2)
    try:
        stored = redis.get(key)
        if stored is not None:
            try:
                oauth_client = importlib.import_module("oauth2client.client")
                latest = oauth_client.Credentials.new_from_json(
                    stored.decode("utf-8") if isinstance(stored, bytes) else stored
                )
            except (TypeError, ValueError, UnicodeDecodeError, AttributeError):
                latest = None
            if latest is not None and not getattr(latest, "invalid", False):
                if not getattr(latest, "access_token_expired", False):
                    return latest
                credentials = latest
        _renew_github_token(credentials, http)
        # GitHub has already retired the old refresh token, so the new one
        # must be saved or the next request fails for good.
        redis.set(key, credentials.to_json())
        return credentials
    finally:
        held = redis.get(lock_key)
        if held in (lock_token, lock_token.encode("ascii")):
            redis.delete(lock_key)


def _renew_github_token(credentials: Any, http: Any) -> None:
    refresh_token = str(getattr(credentials, "refresh_token", "") or "")
    token_uri = str(getattr(credentials, "token_uri", "") or "")
    if not refresh_token or not token_uri:
        raise GithubCredentialError(
            "The GitHub connection has expired; reconnect it in Docassemble"
        )
    from urllib.parse import urlencode

    try:
        response, content = http.request(
            token_uri,
            "POST",
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=urlencode(
                {
                    "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                }
            ),
        )
        payload = json.loads(content.decode("utf-8")) if content else {}
    except (OSError, AttributeError, UnicodeDecodeError, ValueError) as exc:
        raise GithubCredentialError(
            "GitHub could not renew the connection; reconnect it in Docassemble"
        ) from exc
    if (
        int(response.get("status", 0)) != 200
        or not isinstance(payload, dict)
        or not payload.get("access_token")
    ):
        # A refresh token lasts six months and is single use.
        raise GithubCredentialError(
            "The GitHub connection has expired; reconnect it in Docassemble"
        )
    import datetime

    credentials.access_token = str(payload["access_token"])
    credentials.refresh_token = str(payload.get("refresh_token") or refresh_token)
    expires_in = payload.get("expires_in")
    credentials.token_expiry = (
        # oauth2client compares against a naive UTC time.
        datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        + datetime.timedelta(seconds=int(expires_in))
        if expires_in
        else None
    )
    credentials.token_response = payload
    credentials.invalid = False


def github_authorization_url() -> str:
    """Request workflow access using Docassemble's existing OAuth callback.

    Native Docassemble requests repo access but omits workflow access. The
    editor also publishes ALKiln workflows, which need this additional scope.
    Keep the native state validation and credential storage, and do not discard
    the working credentials before the user approves the new authorization.
    """
    app = get_flask_app()
    if not app.config.get("USE_GITHUB") or not app.config.get("ENABLE_PLAYGROUND"):
        raise DocassembleCompatibilityError(
            "GitHub integration and the Playground must be enabled on this server"
        )
    configure_url = _first_endpoint_url(
        ("develop.github_configure", "github_configure")
    )
    if not configure_url:
        raise DocassembleCompatibilityError(
            "Docassemble's GitHub callback is unavailable"
        )
    get_flow = _first_webapp_attr(
        (
            ("docassemble.webapp.develop.helpers", "get_github_flow"),
            ("docassemble.webapp.server", "get_github_flow"),
        ),
        "its GitHub OAuth flow",
    )
    flow = get_flow()
    scopes = flow.scope.split() if isinstance(flow.scope, str) else list(flow.scope)
    flow.scope = " ".join(dict.fromkeys([*scopes, "workflow"]))
    state = secrets.token_urlsafe(32)
    session["github_next"] = json.dumps(
        {"state": state, "path": configure_url, "arguments": {}}
    )
    return str(flow.step1_get_authorize_url(state=state))


def _github_json_request(
    http: Any, url: str, method: str = "GET", body: Optional[Dict[str, Any]] = None
) -> Tuple[Any, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    encoded_body = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        encoded_body = json.dumps(body)
    try:
        response, content = http.request(
            url, method, headers=headers, body=encoded_body
        )
    except ValueError as exc:
        # oauth2client refreshes on a 401 mid-request and cannot parse
        # GitHub's reply; that is a lost connection, not a bad request.
        raise GithubCredentialError(
            "The GitHub connection has expired; reconnect it in Docassemble"
        ) from exc
    try:
        payload = json.loads(content.decode("utf-8")) if content else None
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    return response, payload


def create_github_issue(
    *, repository_url: str, title: str, body: str, user_id: int
) -> Dict[str, Any]:
    """Publish an explicitly reviewed issue using the acting user's connection."""
    repository = normalize_github_repository_url(repository_url)
    http = _github_authorized_http(user_id=user_id)
    response, payload = _github_json_request(
        http,
        _github_repository_api_url(repository) + "/issues",
        "POST",
        {"title": title, "body": body},
    )
    if int(response.status) != 201:
        raise RuntimeError(
            _github_error_message(
                payload,
                "GitHub could not create the issue. Check repository access and whether issues are enabled.",
            )
        )
    return {
        "url": f"{repository['url']}/issues/{int(payload['number'])}",
        "number": payload["number"],
    }


def _github_next_page_url(response: Any) -> Optional[str]:
    """Return the ``rel="next"`` URL from a GitHub ``Link`` header, if any."""
    next_match = re.search(r'<([^>]+)>;\s*rel="next"', str(response.get("link") or ""))
    return next_match.group(1) if next_match else None


def _github_error_message(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict) and payload.get("message"):
        return f"{fallback}: {payload['message']}"
    return fallback


def normalize_github_repository_url(raw_url: str) -> Dict[str, str]:
    """Validate a GitHub repository URL and return its canonical components."""
    value = str(raw_url or "").strip()
    if value.endswith(".git"):
        value = value[:-4]
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname not in {
        "github.com",
        "www.github.com",
    }:
        raise ValueError("Enter an HTTPS GitHub repository URL")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 2 or not all(
        re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts
    ):
        raise ValueError(
            "Enter a GitHub repository URL like https://github.com/owner/repository"
        )
    owner, repository = parts
    return {
        "owner": owner,
        "repository": repository,
        "url": f"https://github.com/{owner}/{repository}",
    }


def is_github_package_path(path: str) -> bool:
    """Whether a repository path is part of the docassemble package Weaver syncs."""
    return bool(
        re.fullmatch(
            r"docassemble/[^/]+/data/(questions|templates|static|sources)/[^/]+",
            path,
        )
        or re.fullmatch(r"docassemble/[^/]+/[^/]+\.py", path)
        # Weaver keeps its workflow and dependency settings in step with
        # these repository files.
        or path in {"pyproject.toml", "setup.py", "LICENSE"}
        or re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path)
    )


def _github_http(*, user_id: Optional[int] = None) -> Tuple[Any, bool]:
    """Return a GitHub HTTP client and whether it is anonymous.

    Public repositories can be read without a GitHub connection, so callers
    that only read fall back to an anonymous client.
    """
    try:
        return _github_authorized_http(user_id=user_id), False
    except GithubCredentialError:
        return importlib.import_module("httplib2").Http(), True


def _github_repository_api_url(repository: Dict[str, str]) -> str:
    return (
        "https://api.github.com/repos/"
        f"{quote(repository['owner'], safe='')}/{quote(repository['repository'], safe='')}"
    )


def get_github_branch_head(
    *, repository_url: str, ref: str, user_id: Optional[int] = None
) -> Dict[str, Any]:
    """Read a branch's head commit and file paths without downloading files.

    Shaped like a missing-ref repository snapshot, with every file's content
    left empty, for checks that only need the head and which paths exist.
    """
    repository = normalize_github_repository_url(repository_url)
    http, _anonymous = _github_http(user_id=user_id)
    base_url = _github_repository_api_url(repository)
    response, commit = _github_json_request(
        http, f"{base_url}/commits/{quote(ref, safe='')}"
    )
    status = int(response.get("status", 0))
    if status != 200 or not isinstance(commit, dict):
        if not _github_ref_is_missing(status, commit):
            raise DocassembleCompatibilityError(
                _github_error_message(commit, f"GitHub could not read {ref}")
            )
        response, repo_info = _github_json_request(http, base_url)
        exists = int(response.get("status", 0)) == 200 and isinstance(repo_info, dict)
        return {
            **repository,
            "branch": ref,
            "sha": "",
            "files": {},
            "missing": True,
            "repository_exists": exists,
            "default_branch": str(
                (repo_info if exists else {}).get("default_branch") or "main"
            ),
        }
    tree_sha = str(((commit.get("commit") or {}).get("tree") or {}).get("sha") or "")
    response, tree = _github_json_request(
        http, f"{base_url}/git/trees/{quote(tree_sha, safe='')}?recursive=1"
    )
    if int(response.get("status", 0)) != 200 or not isinstance(tree, dict):
        raise DocassembleCompatibilityError(
            _github_error_message(tree, f"GitHub could not list the files on {ref}")
        )
    # GitHub truncates trees past 100,000 entries, far beyond any
    # docassemble package.
    return {
        **repository,
        "branch": ref,
        "sha": str(commit.get("sha") or ""),
        "files": {
            str(item["path"]): b""
            for item in tree.get("tree") or []
            if isinstance(item, dict) and item.get("type") == "blob"
        },
        "missing": False,
    }


def get_github_repository_snapshot(
    *,
    repository_url: str,
    user_id: Optional[int] = None,
    ref: Optional[str] = None,
    allow_missing: bool = False,
    include_all_files: bool = False,
) -> Dict[str, Any]:
    """Read one GitHub repository tree, using OAuth when available.

    An anonymous client is deliberately supported so importing a public URL is
    never limited to repositories owned by the connected GitHub account.
    """
    repository = normalize_github_repository_url(repository_url)
    http, anonymous = _github_http(user_id=user_id)
    base_url = _github_repository_api_url(repository)
    if anonymous:
        selected_ref = str(ref or "HEAD").strip()
        if not re.fullmatch(
            r"[A-Za-z0-9._/-]+", selected_ref
        ) or selected_ref.startswith("-"):
            raise ValueError("Enter a valid Git branch or commit")
        if re.fullmatch(r"[0-9a-fA-F]{40}", selected_ref):
            commit_sha = selected_ref
        else:
            try:
                result = subprocess.run(
                    ["git", "ls-remote", repository["url"], selected_ref],
                    check=False,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired as exc:
                raise DocassembleCompatibilityError(
                    "GitHub took too long to resolve that branch; try again or enter a commit SHA"
                ) from exc
            except OSError as exc:
                raise DocassembleCompatibilityError(
                    "Docassemble could not run Git to resolve that branch; try again or enter a commit SHA"
                ) from exc
            lines = result.stdout.splitlines()
            commit_sha = lines[0].split()[0] if lines else ""
            if result.returncode != 0 or not re.fullmatch(
                r"[0-9a-fA-F]{40}", commit_sha
            ):
                if allow_missing and result.returncode == 0:
                    return {
                        **repository,
                        "branch": selected_ref,
                        "sha": "",
                        "files": {},
                        "private": False,
                        "missing": True,
                        "repository_exists": True,
                    }
                raise DocassembleCompatibilityError(
                    "GitHub repository was not found, is private, or does not contain that branch"
                )
        archive_url = (
            f"https://codeload.github.com/{quote(repository['owner'], safe='')}/"
            f"{quote(repository['repository'], safe='')}/tar.gz/{commit_sha}"
        )
        repo_info: Dict[str, Any] = {"private": False}
    else:
        response, repo_info = _github_json_request(http, base_url)
        status = int(response.get("status", 0))
        if status != 200 or not isinstance(repo_info, dict):
            if allow_missing and status in _GITHUB_NO_SUCH_REF_STATUSES:
                return {
                    **repository,
                    "branch": str(ref or "main"),
                    "sha": "",
                    "files": {},
                    "private": None,
                    "missing": True,
                    "repository_exists": False,
                }
            if status == 404:
                message = "GitHub repository was not found or is private"
            else:
                message = "GitHub could not read the repository"
            raise DocassembleCompatibilityError(
                _github_error_message(repo_info, message)
            )

        selected_ref = str(ref or repo_info.get("default_branch") or "main").strip()
        response, commit = _github_json_request(
            http, f"{base_url}/commits/{quote(selected_ref, safe='')}"
        )
        commit_status = int(response.get("status", 0))
        if commit_status != 200 or not isinstance(commit, dict):
            if allow_missing and _github_ref_is_missing(commit_status, commit):
                return {
                    **repository,
                    "branch": selected_ref,
                    "sha": "",
                    "files": {},
                    "private": bool(repo_info.get("private")),
                    "missing": True,
                    "repository_exists": True,
                    "default_branch": str(repo_info.get("default_branch") or "main"),
                }
            raise DocassembleCompatibilityError(
                _github_error_message(commit, f"GitHub could not read {selected_ref}")
            )
        commit_sha = str(commit.get("sha") or "").strip()
        archive_url = f"{base_url}/tarball/{quote(commit_sha, safe='')}"
    if not commit_sha:
        raise DocassembleCompatibilityError("GitHub did not return a repository commit")

    # One archive request avoids GitHub's low anonymous API limit. A valid
    # public package can contain hundreds of templates; reading each through
    # /git/blobs would otherwise fail halfway through for users who have not
    # connected a GitHub account.
    archive_headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    response, archive_content = http.request(
        archive_url, "GET", headers=archive_headers
    )
    archive_status = int(response.get("status", 0))
    if archive_status in {301, 302, 303, 307, 308} and response.get("location"):
        response, archive_content = http.request(
            str(response["location"]), "GET", headers=archive_headers
        )
        archive_status = int(response.get("status", 0))
    if archive_status != 200:
        raise DocassembleCompatibilityError(
            "GitHub could not download the repository archive"
        )

    files: Dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_content), mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile() or "/" not in member.name:
                    continue
                path = member.name.split("/", 1)[1]
                if not include_all_files and re.fullmatch(
                    r"docassemble/[^/]+/data/(questions|templates|static|sources)/.+/.+",
                    path,
                ):
                    raise DocassembleCompatibilityError(
                        "The repository contains nested files under a docassemble data directory; "
                        "move them directly into questions, templates, static, or sources before importing"
                    )
                if not include_all_files and not is_github_package_path(path):
                    continue
                if member.size > 25 * 1024 * 1024:
                    raise DocassembleCompatibilityError(
                        f"The repository file {path} is too large to import"
                    )
                stream = archive.extractfile(member)
                if stream is not None:
                    files[path] = stream.read()
    except (tarfile.TarError, OSError) as exc:
        raise DocassembleCompatibilityError(
            "GitHub returned an invalid repository archive"
        ) from exc

    return {
        **repository,
        "branch": selected_ref,
        "sha": commit_sha,
        "files": files,
        "private": bool(repo_info.get("private")),
        "repository_exists": True,
        "default_branch": str(repo_info.get("default_branch") or ""),
    }


def get_github_publish_owners(*, user_id: Optional[int] = None) -> List[Dict[str, str]]:
    """List the personal account and organizations visible to GitHub OAuth."""
    http = _github_authorized_http(user_id=user_id)
    response, user = _github_json_request(http, "https://api.github.com/user")
    if int(response.get("status", 0)) != 200 or not isinstance(user, dict):
        raise DocassembleCompatibilityError(
            _github_error_message(user, "GitHub did not return the connected account")
        )
    user_login = str(user.get("login") or "").strip()
    if not user_login:
        raise DocassembleCompatibilityError(
            "GitHub did not return a username for the connected account"
        )

    owners = [{"login": user_login, "type": "user"}]
    url: Optional[str] = "https://api.github.com/user/orgs?per_page=100"
    while url:
        response, organizations = _github_json_request(http, url)
        if int(response.get("status", 0)) != 200 or not isinstance(organizations, list):
            raise DocassembleCompatibilityError(
                _github_error_message(
                    organizations, "GitHub did not return your organizations"
                )
            )
        owners.extend(
            {"login": str(org["login"]), "type": "organization"}
            for org in organizations
            if isinstance(org, dict) and org.get("login")
        )
        url = _github_next_page_url(response)
    return owners


def default_github_owner(owners: List[Dict[str, str]], server_owner: str = "") -> str:
    """The owner to suggest for a new interview's GitHub repository.

    ``owners`` is what :func:`get_github_publish_owners` lists, and
    ``server_owner`` the server's ``github issues: default repository owner``.
    The server's owner comes first when the user can push to it: people who
    share a server usually publish there even when they belong to several
    organizations. Otherwise it is the first organization, since interviews
    are almost always published under one, or else the personal account.

    It is empty when there are no owners; a generated interview then falls
    back to the server's setting by itself.
    """
    server_login = next(
        (
            owner["login"]
            for owner in owners
            if server_owner and owner["login"].lower() == server_owner.lower()
        ),
        None,
    )
    if server_login:
        return server_login
    return next(
        (owner["login"] for owner in owners if owner["type"] == "organization"),
        owners[0]["login"] if owners else "",
    )


def get_default_github_owner(
    *, user_id: Optional[int] = None, server_owner: str = ""
) -> str:
    """:func:`default_github_owner` for the user's connected GitHub account."""
    try:
        owners = get_github_publish_owners(user_id=user_id)
    except Exception:
        # No connection, an expired credential or a GitHub outage: none of
        # these should stop a project from being created.
        return ""
    return default_github_owner(owners, server_owner)


def get_github_repository_branches(
    *,
    owner: str,
    repository: str,
    user_id: Optional[int] = None,
    allow_anonymous: bool = False,
) -> Dict[str, Any]:
    """List all branches of one repository through the connected GitHub account.

    With ``allow_anonymous``, a user without a GitHub connection can still
    list a public repository's branches, as the Playground's pull page can.
    """
    if allow_anonymous:
        http, _anonymous = _github_http(user_id=user_id)
    else:
        http = _github_authorized_http(user_id=user_id)
    base_url = (
        "https://api.github.com/repos/"
        f"{quote(owner, safe='')}/{quote(repository, safe='')}"
    )
    response, repo_info = _github_json_request(http, base_url)
    status = int(response.get("status", 0))
    if status == 404:
        return {"repository_exists": False, "default_branch": "main", "branches": []}
    if status != 200 or not isinstance(repo_info, dict):
        raise DocassembleCompatibilityError(
            _github_error_message(repo_info, "GitHub could not read the repository")
        )

    branches: List[str] = []
    url: Optional[str] = f"{base_url}/branches?per_page=100"
    while url:
        response, payload = _github_json_request(http, url)
        if int(response.get("status", 0)) != 200 or not isinstance(payload, list):
            raise DocassembleCompatibilityError(
                _github_error_message(payload, "GitHub could not list branches")
            )
        branches.extend(
            str(branch["name"])
            for branch in payload
            if isinstance(branch, dict) and branch.get("name")
        )
        next_url = _github_next_page_url(response)
        if next_url and not next_url.startswith(f"{base_url}/branches?"):
            raise DocassembleCompatibilityError(
                "GitHub returned an invalid branch page"
            )
        url = next_url
    return {
        "repository_exists": True,
        "default_branch": str(repo_info.get("default_branch") or "main"),
        "branches": list(dict.fromkeys(branches)),
    }


def get_github_merge_base(
    *, repository_url: str, base: str, head: str, user_id: Optional[int] = None
) -> Optional[str]:
    """Return the newest commit ``base`` and ``head`` share, or None if none."""
    repository = normalize_github_repository_url(repository_url)
    http, _anonymous = _github_http(user_id=user_id)
    response, comparison = _github_json_request(
        http,
        f"{_github_repository_api_url(repository)}"
        f"/compare/{quote(base, safe='')}...{quote(head, safe='')}",
    )
    status = int(response.get("status", 0))
    if status == 404:
        return None
    if status != 200 or not isinstance(comparison, dict):
        raise DocassembleCompatibilityError(
            _github_error_message(comparison, "GitHub could not compare the branches")
        )
    return str((comparison.get("merge_base_commit") or {}).get("sha") or "") or None


WORKFLOW_ACCESS_GRANTED = "granted"
WORKFLOW_ACCESS_UNKNOWN = "unknown"
WORKFLOW_ACCESS_MISSING_SCOPE = "missing_scope"
WORKFLOW_ACCESS_APP_NOT_INSTALLED = "app_not_installed"
WORKFLOW_ACCESS_APP_PENDING_APPROVAL = "app_pending_approval"
WORKFLOW_ACCESS_APP_MISSING_PERMISSION = "app_missing_permission"


def _workflow_access(
    status: str, message: str = "", action: str = "", url: str = ""
) -> Dict[str, str]:
    return {"status": status, "message": message, "action": action, "url": url}


def _github_user_installations(http: Any) -> Optional[List[Dict[str, Any]]]:
    """List the GitHub App installations a user token can use, or None.

    Only a GitHub App user token may call this endpoint; an OAuth App token
    gets a 403, which is how the caller tells the two kinds apart.
    """
    installations: List[Dict[str, Any]] = []
    url: Optional[str] = "https://api.github.com/user/installations?per_page=100"
    while url:
        response, payload = _github_json_request(http, url)
        if int(response.get("status", 0)) != 200 or not isinstance(payload, dict):
            return None
        installations.extend(
            entry
            for entry in payload.get("installations") or []
            if isinstance(entry, dict)
        )
        url = _github_next_page_url(response)
    return installations


def get_github_workflow_access(
    owners: Sequence[str], *, user_id: Optional[int] = None, http: Any = None
) -> Dict[str, Any]:
    """Explain whether the GitHub connection can write ``.github/workflows``.

    GitHub rejects workflow files unless the token may change workflows, and
    it reports that as a bare 403 or 404. What "may" means depends on how the
    server connects to GitHub:

    * An OAuth App token needs the ``workflow`` scope, which only Weaver's own
      Configure GitHub link requests; reconnecting through it fixes this.
    * A GitHub App ignores scopes. The App needs the Workflows (write)
      repository permission, it must be installed on the owning account, and
      every installation has to accept a permission change before it applies.

    Returns ``{"token_type": ..., "owners": {login: access}}`` where each
    access has ``status``, ``message``, ``action`` and ``url``. Anything that
    cannot be determined is ``unknown`` rather than an error, so a failed
    check never blocks publishing.
    """
    unknown = _workflow_access(WORKFLOW_ACCESS_UNKNOWN)
    result: Dict[str, Any] = {
        "token_type": "unknown",
        "owners": {owner: dict(unknown) for owner in owners},
    }
    if http is None:
        http = _github_authorized_http(user_id=user_id)
    response, _user = _github_json_request(http, "https://api.github.com/user")
    if int(response.get("status", 0)) != 200:
        return result
    scope_header = response.get("x-oauth-scopes")
    scopes = {
        scope.strip() for scope in str(scope_header or "").split(",") if scope.strip()
    }
    installations = None if scopes else _github_user_installations(http)

    if installations is None:
        if scope_header is None:
            return result
        result["token_type"] = "oauth_app"
        if "workflow" in scopes:
            access = _workflow_access(WORKFLOW_ACCESS_GRANTED)
        else:
            access = _workflow_access(
                WORKFLOW_ACCESS_MISSING_SCOPE,
                "The GitHub connection was made without permission to change "
                "workflows. Use Configure GitHub to reconnect and approve "
                "workflow access.",
                "reconnect",
            )
        result["owners"] = {owner: dict(access) for owner in owners}
        return result

    result["token_type"] = "github_app"
    by_account = {
        str((entry.get("account") or {}).get("login") or "").lower(): entry
        for entry in installations
    }
    app_slug = next(
        (
            str(entry.get("app_slug"))
            for entry in installations
            if entry.get("app_slug")
        ),
        "",
    )
    app_permissions: Dict[str, Optional[Dict[str, Any]]] = {}

    def requested_permissions(slug: str) -> Optional[Dict[str, Any]]:
        if slug not in app_permissions:
            response, app = _github_json_request(
                http, f"https://api.github.com/apps/{quote(slug, safe='')}"
            )
            permissions = app.get("permissions") if isinstance(app, dict) else None
            app_permissions[slug] = (
                permissions
                if int(response.get("status", 0)) == 200
                and isinstance(permissions, dict)
                else None
            )
        return app_permissions[slug]

    for owner in owners:
        installation = by_account.get(owner.lower())
        if installation is None:
            result["owners"][owner] = _workflow_access(
                WORKFLOW_ACCESS_APP_NOT_INSTALLED,
                f"The GitHub App this server uses is not installed on {owner}, "
                "so it cannot publish there. Install the App on that account "
                "and give it access to the repository, then publish again.",
                "install",
                (
                    f"https://github.com/apps/{quote(app_slug, safe='')}"
                    "/installations/new"
                    if app_slug
                    else ""
                ),
            )
            continue
        granted = installation.get("permissions") or {}
        if granted.get("workflows") == "write":
            result["owners"][owner] = _workflow_access(WORKFLOW_ACCESS_GRANTED)
            continue
        slug = str(installation.get("app_slug") or app_slug)
        requested = requested_permissions(slug) if slug else None
        if requested is not None and requested.get("workflows") == "write":
            result["owners"][owner] = _workflow_access(
                WORKFLOW_ACCESS_APP_PENDING_APPROVAL,
                f"The GitHub App asks for permission to change workflows, but "
                f"{owner} has not approved that request yet. An owner of "
                f"{owner} must review and accept the App's updated permissions "
                "in its GitHub settings.",
                "approve",
                str(installation.get("html_url") or ""),
            )
        else:
            result["owners"][owner] = _workflow_access(
                WORKFLOW_ACCESS_APP_MISSING_PERMISSION,
                "The GitHub App this server uses cannot change workflows. A "
                "server administrator must set the App's Workflows repository "
                "permission to Read and write, and each account that installed "
                "it must then accept the updated permissions.",
                "admin",
            )
    return result


def _diagnose_workflow_rejection(http: Any, owner: str) -> Dict[str, str]:
    """Say why GitHub refused workflow files, without failing the publish."""
    try:
        access = get_github_workflow_access([owner], http=http)["owners"][owner]
    except Exception:
        # The publish already succeeded without workflows; a failed diagnosis
        # only costs the specific explanation.
        return _workflow_access(WORKFLOW_ACCESS_UNKNOWN)
    if access.get("status") == WORKFLOW_ACCESS_GRANTED:
        # The permission is there, so GitHub refused for another reason.
        return _workflow_access(WORKFLOW_ACCESS_UNKNOWN)
    return access


def ensure_github_repository(
    *,
    owner: str,
    repository: str,
    description: str = "",
    owner_type: Optional[str] = None,
    user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Find or create a repository under a selected authenticated owner.

    Docassemble creates missing repositories only under ``/user/repos``.  For
    organizations, Weaver creates the empty repository first and then commits
    into it through :func:`publish_github_package`.

    Pass ``owner_type`` when the caller already resolved the owner against
    :func:`get_github_publish_owners`; that skips a second ``/user/orgs``
    pagination walk on every publish.  Background callers must also pass
    ``user_id`` so credential lookup does not depend on a Flask request user.
    """
    if owner_type:
        selected = {"login": str(owner).strip(), "type": str(owner_type)}
    else:
        owners = get_github_publish_owners(user_id=user_id)
        found = next(
            (
                item
                for item in owners
                if item["login"].casefold() == str(owner).strip().casefold()
            ),
            None,
        )
        if found is None:
            raise ValueError("Choose a GitHub account or organization from the list")
        selected = found

    http = _github_authorized_http(user_id=user_id)
    encoded_owner = quote(selected["login"], safe="")
    encoded_repository = quote(repository, safe="")
    response, repo = _github_json_request(
        http, f"https://api.github.com/repos/{encoded_owner}/{encoded_repository}"
    )
    status = int(response.get("status", 0))
    if status == 200 and isinstance(repo, dict):
        if not (repo.get("permissions") or {}).get("push", True):
            raise DocassembleCompatibilityError(
                f"You do not have permission to push to {selected['login']}/{repository}"
            )
        repo["created_by_weaver"] = False
        return repo
    if status != 404:
        raise DocassembleCompatibilityError(
            _github_error_message(repo, "GitHub could not check the repository")
        )

    if selected["type"] == "organization":
        create_url = f"https://api.github.com/orgs/{encoded_owner}/repos"
    else:
        create_url = "https://api.github.com/user/repos"
    response, repo = _github_json_request(
        http,
        create_url,
        "POST",
        {
            "name": repository,
            "description": description,
            # GitHub's Git Database API rejects every blob/tree/ref operation
            # with 409 while a repository has no commits.  An initial commit
            # makes the repository immediately usable by the package upload
            # below; its standalone tree replaces this generated README.
            "auto_init": True,
        },
    )
    if int(response.get("status", 0)) != 201 or not isinstance(repo, dict):
        raise DocassembleCompatibilityError(
            _github_error_message(
                repo,
                f"GitHub could not create {selected['login']}/{repository}",
            )
        )
    repo["created_by_weaver"] = True
    return repo


def _github_tree_blobs(
    http: Any, repository_path: str, commit_sha: str
) -> Optional[List[Dict[str, str]]]:
    """Return every file entry on a commit, or ``None`` if it cannot be read whole."""
    response, tree = _github_json_request(
        http, f"{repository_path}/git/trees/{commit_sha}?recursive=1"
    )
    if (
        int(response.get("status", 0)) != 200
        or not isinstance(tree, dict)
        or not isinstance(tree.get("tree"), list)
        or tree.get("truncated")
    ):
        return None
    return [
        {key: str(entry[key]) for key in ("path", "mode", "type", "sha")}
        for entry in tree["tree"]
        if isinstance(entry, dict)
        and entry.get("type") == "blob"
        and all(key in entry for key in ("path", "mode", "type", "sha"))
    ]


def _original_license(info: Mapping[str, Any]) -> Optional[bytes]:
    """An explicit subsequent manifest edit supersedes the imported file."""
    saved = info.get("weaver_imported_license")
    if (
        isinstance(saved, dict)
        and isinstance(saved.get("name"), str)
        and saved["name"] == info.get("license")
    ):
        try:
            return base64.b64decode(saved["content_b64"], validate=True)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(
                "Cannot read the saved LICENSE. Check the package manifest."
            ) from exc
    return None


def _replace_zip_license(archive: IO[bytes], package: str, notice: bytes) -> IO[bytes]:
    """Copy the native archive, keeping member metadata and only replacing LICENSE."""
    output = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(archive) as source, zipfile.ZipFile(output, "w") as target:
            license_path = f"docassemble-{package}/LICENSE"
            for entry in source.infolist():
                if entry.filename == license_path:
                    target.writestr(copy(entry), notice)
                else:
                    with source.open(entry) as reader, target.open(
                        copy(entry), "w"
                    ) as writer:
                        shutil.copyfileobj(reader, writer)
            if license_path not in source.namelist():
                target.writestr(license_path, notice)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise


def build_project_zip(
    *,
    package: str,
    project: str,
    user_id: int,
    package_info: Dict[str, Any],
    author_name: str,
    author_email: str,
) -> IO[bytes]:
    """Use the native Playground ZIP builder on both 1.9 and 1.10.

    Returns the builder's open temporary file, rewound, so the caller can stream
    it. Closing it deletes the file; the caller owns that.
    """
    builder = _first_webapp_attr(
        (
            ("docassemble.webapp.files", "make_package_zip"),
            ("docassemble.webapp.files.savedfile", "make_package_zip"),
        ),
        "its Playground ZIP builder",
    )
    info = dict(package_info)
    notice = _original_license(info)
    info.pop("weaver_imported_license", None)
    info.setdefault("modtime", time.time())
    author = {
        "id": user_id,
        "author name": author_name,
        "author email": author_email,
        "author name and email": f"{author_name} <{author_email}>",
    }
    archive = builder(package, info, author, "UTC", current_project=project)
    try:
        archive.seek(0)
        if notice is not None:
            with archive:
                return _replace_zip_license(archive, package, notice)
    except BaseException:
        archive.close()
        raise
    return archive


def build_github_package_snapshot(
    *,
    package: str,
    project: str,
    user_id: int,
    package_info: Dict[str, Any],
    author_name: str,
    author_email: str,
    manifest_path: str = "",
    extra_repository_files: Optional[Mapping[str, Union[str, bytes]]] = None,
    directory: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Build the exact local package tree that the GitHub publisher will commit.

    The returned mapping contains file bytes and Git mode so preview and publish
    can hash and compare one deterministic snapshot rather than a list of names.
    """
    make_package_dir = _first_webapp_attr(
        (
            ("docassemble.webapp.files", "make_package_dir"),
            ("docassemble.webapp.files.savedfile", "make_package_dir"),
        ),
        "its Playground package builder",
    )
    package_data = dict(package_info)
    original_license = _original_license(package_data)
    package_data.pop("weaver_imported_license", None)
    manifest_path = str(manifest_path or "")
    if manifest_path and os.path.isfile(manifest_path):
        package_data["modtime"] = os.path.getmtime(manifest_path)
    else:
        package_data.setdefault("modtime", 0)

    display_name = str(author_name or "Account").strip() or "Account"
    author_info = {
        "id": user_id,
        "author name": display_name,
        "author email": author_email,
        "author name and email": (
            f"{display_name} <{author_email}>" if author_email else display_name
        ),
    }
    created_directory = directory is None
    package_directory = str(
        directory or tempfile.mkdtemp(prefix="weaver-github-preview-")
    )
    try:
        make_package_dir(
            package,
            package_data,
            author_info,
            directory=package_directory,
            current_project=project,
        )
        packagedir = os.path.join(package_directory, f"docassemble-{package}")
        if not os.path.isdir(packagedir):
            raise DocassembleCompatibilityError(
                "Docassemble did not create the GitHub package directory"
            )
        if original_license is not None:
            pathlib.Path(packagedir, "LICENSE").write_bytes(original_license)
        for relative_path, content in (extra_repository_files or {}).items():
            normalized_path = posixpath.normpath(str(relative_path).replace("\\", "/"))
            if (
                normalized_path in {"", ".", ".."}
                or normalized_path.startswith("../")
                or normalized_path.startswith("/")
            ):
                raise ValueError(
                    "Extra GitHub package paths must stay inside the repository"
                )
            destination = os.path.join(packagedir, *normalized_path.split("/"))
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            if isinstance(content, bytes):
                with open(destination, "wb") as stream:
                    stream.write(content)
            else:
                with open(destination, "w", encoding="utf-8") as stream:
                    stream.write(str(content))

        files: Dict[str, Dict[str, Any]] = {}
        for root, _directories, filenames in os.walk(packagedir):
            for filename in filenames:
                full_path = os.path.join(root, filename)
                relative_path = os.path.relpath(full_path, packagedir).replace(
                    os.sep, "/"
                )
                with open(full_path, "rb") as stream:
                    content = stream.read()
                files[relative_path] = {
                    "content": content,
                    "mode": "100755" if os.access(full_path, os.X_OK) else "100644",
                }
        if not files:
            raise ValueError("The generated GitHub package is empty")
        return dict(sorted(files.items()))
    finally:
        if created_directory:
            shutil.rmtree(package_directory, ignore_errors=True)


def github_package_snapshot_revision(files: Mapping[str, Mapping[str, Any]]) -> str:
    """Return a stable digest for a packaged tree, including path/mode/bytes."""
    import hashlib

    digest = hashlib.sha256()
    for path in sorted(files):
        item = files[path]
        digest.update(path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(item.get("mode") or "100644").encode("ascii"))
        digest.update(b"\0")
        content = item.get("content", b"")
        digest.update(content if isinstance(content, bytes) else str(content).encode())
        digest.update(b"\0")
    return digest.hexdigest()


def publish_github_package(
    *,
    owner: str,
    repository: str,
    package: str,
    project: str,
    user_id: int,
    package_info: Dict[str, Any],
    author_name: str,
    author_email: str,
    branch: str,
    commit_message: str,
    manifest_path: str = "",
    default_branch: str = "",
    on_progress: Optional[Callable[[str, int], None]] = None,
    extra_repository_files: Optional[Mapping[str, Union[str, bytes]]] = None,
    preserved_path_prefixes: Sequence[str] = (),
    managed_paths: Collection[str] = (),
    expected_remote_sha: Optional[str] = None,
    expected_source_revision: Optional[str] = None,
    credential_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Commit a generated Playground package through GitHub's Git API.

    The native Playground publisher shells out to Git over SSH and then
    redirects the browser away from Weaver.  The editor already has the
    authorized GitHub connection, so the Git database API is a better fit: it
    works for personal and organization repositories and needs no SSH key.

    One blob upload per file means a template-heavy project takes far longer
    than a web request should, so this runs in Docassemble's Celery worker.
    ``on_progress`` receives ``(message, percent)`` on this function's own
    0-100 scale for the caller to surface while it runs.

    ``manifest_path`` supplies the modification time Docassemble's package
    builder expects, and ``default_branch`` is the repository's default branch,
    used as the starting point when ``branch`` does not exist yet.

    Files already on the branch under ``preserved_path_prefixes`` survive the
    commit unless they are in ``managed_paths``, which this publish decides
    for itself: a workflow someone added on GitHub is kept, while a standard
    workflow the author turned off is removed.

    ``user_id`` owns the Playground files. ``credential_user_id`` identifies
    the signed-in publisher when editing someone else's Playground; omitting
    it preserves the single-account behavior of existing callers and jobs.
    """

    def report(message: str, percent: int) -> None:
        if on_progress is None:
            return
        try:
            on_progress(message, max(0, min(100, int(percent))))
        except Exception:
            # Progress reporting must never abort a publish that is working.
            pass

    manifest_path = str(manifest_path or "")
    default_branch = str(default_branch or "").strip()

    # Create the staging directory here rather than letting Docassemble pick a
    # temporary one: if the package build fails partway through the copy, the
    # ``finally`` below still knows what to remove.
    package_directory = tempfile.mkdtemp(prefix="weaver-github-")
    try:
        report("Building the package from the Playground project.", 5)
        files = build_github_package_snapshot(
            package=package,
            project=project,
            user_id=user_id,
            package_info=package_info,
            author_name=author_name,
            author_email=author_email,
            manifest_path=manifest_path,
            extra_repository_files=extra_repository_files,
            directory=package_directory,
        )
        source_revision = github_package_snapshot_revision(files)
        if (
            expected_source_revision is not None
            and source_revision != expected_source_revision
        ):
            raise ValueError(
                "The Playground package changed after its publish preview. "
                "Preview the current files again before publishing."
            )
        display_name = str(author_name or "Account").strip() or "Account"

        http = _github_authorized_http(
            user_id=user_id if credential_user_id is None else credential_user_id
        )
        repository_path = (
            f"https://api.github.com/repos/{quote(str(owner), safe='')}/"
            f"{quote(str(repository), safe='')}"
        )
        branch_ref = quote(str(branch), safe="/")
        ref_url = f"{repository_path}/git/ref/heads/{branch_ref}"
        ref_update_url = f"{repository_path}/git/refs/heads/{branch_ref}"

        target_branch_exists = False
        parent_sha: Optional[str] = None
        response, ref = _github_json_request(http, ref_url)
        ref_status = int(response.get("status", 0))
        if ref_status == 200 and isinstance(ref, dict):
            parent_sha = str((ref.get("object") or {}).get("sha") or "") or None
            target_branch_exists = True
        elif ref_status == 409:
            # GitHub does not permit even blob creation through the Git
            # Database API until an empty repository has its first commit.
            # This also repairs repositories created by an older Weaver
            # version without ``auto_init``.
            response, initialized = _github_json_request(
                http,
                f"{repository_path}/contents/.gitkeep",
                "PUT",
                {
                    "message": "Initialize repository for ALWeaver publishing",
                    "content": "Cg==",
                },
            )
            if int(response.get("status", 0)) != 201 or not isinstance(
                initialized, dict
            ):
                raise DocassembleCompatibilityError(
                    _github_error_message(
                        initialized, "GitHub could not initialize the empty repository"
                    )
                )
            parent_sha = str((initialized.get("commit") or {}).get("sha") or "") or None
            if not parent_sha:
                raise DocassembleCompatibilityError(
                    "GitHub did not return the initial repository commit"
                )
            initialized_branch = default_branch or "main"
            default_branch = initialized_branch
            target_branch_exists = branch == initialized_branch
        elif ref_status not in _GITHUB_NO_SUCH_REF_STATUSES:
            raise DocassembleCompatibilityError(
                _github_error_message(ref, "GitHub could not read the target branch")
            )
        # If the requested branch does not exist, base it on the repository's
        # default branch when one is available.  A repository Weaver just
        # created has no commits at all, so it simply starts without a parent.
        if not target_branch_exists and default_branch and default_branch != branch:
            default_ref_url = (
                f"{repository_path}/git/ref/heads/{quote(default_branch, safe='/')}"
            )
            response, default_ref = _github_json_request(http, default_ref_url)
            default_status = int(response.get("status", 0))
            if default_status == 200 and isinstance(default_ref, dict):
                parent_sha = (
                    str((default_ref.get("object") or {}).get("sha") or "") or None
                )
            elif default_status not in _GITHUB_NO_SUCH_REF_STATUSES:
                raise DocassembleCompatibilityError(
                    _github_error_message(
                        default_ref, "GitHub could not read the default branch"
                    )
                )
        if (
            expected_remote_sha is not None
            and (parent_sha or "") != expected_remote_sha
        ):
            raise ValueError(
                f"GitHub branch {branch!r} changed after the publish preview. "
                "Review its latest changes before publishing; no files were committed."
            )

        tree_entries: List[Dict[str, str]] = []
        total_files = len(files)
        for index, relative_path in enumerate(files, start=1):
            file_data = files[relative_path]
            report(
                f"Uploading {relative_path} ({index} of {total_files}).",
                15 + int(70 * (index - 1) / total_files),
            )
            encoded_content = base64.b64encode(file_data["content"]).decode("ascii")
            response, blob = _github_json_request(
                http,
                f"{repository_path}/git/blobs",
                "POST",
                {"content": encoded_content, "encoding": "base64"},
            )
            if int(response.get("status", 0)) != 201 or not isinstance(blob, dict):
                raise DocassembleCompatibilityError(
                    _github_error_message(
                        blob, f"GitHub could not upload {relative_path}"
                    )
                )
            blob_sha = str(blob.get("sha") or "").strip()
            if not blob_sha:
                raise DocassembleCompatibilityError(
                    f"GitHub did not return a blob for {relative_path}"
                )
            tree_entries.append(
                {
                    "path": relative_path,
                    "mode": file_data["mode"],
                    "type": "blob",
                    "sha": blob_sha,
                }
            )

        # Deliberately no ``base_tree``: the walk above already covers every
        # file in the package, so posting a standalone tree replaces the branch
        # contents.  Extending the parent tree instead would leave files the
        # author deleted or renamed in the Playground behind forever, which is
        # not what the native ``git add .`` publisher did.  Only the prefixes
        # the caller names, such as ``.github/``, are carried over.
        prior_entries: Optional[List[Dict[str, str]]] = None
        if parent_sha and preserved_path_prefixes:
            prior_entries = _github_tree_blobs(http, repository_path, parent_sha)
            if prior_entries is None:
                raise DocassembleCompatibilityError(
                    "Weaver could not read the existing repository files, so it "
                    "could not keep the ones it does not manage. No commit was "
                    "published."
                )
            published_paths = {entry["path"] for entry in tree_entries}
            managed = set(managed_paths)
            tree_entries.extend(
                entry
                for entry in prior_entries
                if entry["path"].startswith(tuple(preserved_path_prefixes))
                and entry["path"] not in published_paths
                and entry["path"] not in managed
            )
        report("Creating the package tree.", 88)
        warnings: List[str] = []
        skipped_workflows: List[str] = []
        workflow_access: Dict[str, str] = {}
        response, tree = _github_json_request(
            http, f"{repository_path}/git/trees", "POST", {"tree": tree_entries}
        )
        if int(response.get("status", 0)) != 201 or not isinstance(tree, dict):
            if int(response.get("status", 0)) in {403, 404} and any(
                entry["path"].startswith(".github/workflows/") for entry in tree_entries
            ):
                # GitHub can hide workflow permission failures behind a 404.
                # Retry once without workflow changes. A standalone tree must
                # retain the parent's workflows or this would delete them.
                skipped_workflows = [
                    entry["path"]
                    for entry in tree_entries
                    if entry["path"].startswith(".github/workflows/")
                ]
                tree_entries = [
                    entry
                    for entry in tree_entries
                    if not entry["path"].startswith(".github/workflows/")
                ]
                if parent_sha:
                    if prior_entries is None:
                        prior_entries = _github_tree_blobs(
                            http, repository_path, parent_sha
                        )
                    if prior_entries is None:
                        raise DocassembleCompatibilityError(
                            "GitHub rejected workflow changes, and Weaver could not "
                            "read the existing workflows safely. No commit was published."
                        )
                    tree_entries.extend(
                        entry
                        for entry in prior_entries
                        if entry["path"].startswith(".github/workflows/")
                    )
                report(
                    "Publishing other files while preserving existing workflows.", 90
                )
                response, tree = _github_json_request(
                    http, f"{repository_path}/git/trees", "POST", {"tree": tree_entries}
                )
                workflow_access = _diagnose_workflow_rejection(http, str(owner))
                reason = workflow_access.get("message") or (
                    "Use Configure GitHub to grant workflow access and publish "
                    "again, or add the workflows manually using the ALKiln "
                    "setup guide."
                )
                warnings.append(
                    "GitHub rejected the workflow changes. The other project files "
                    f"were published and existing workflows were preserved. {reason}"
                )
        if int(response.get("status", 0)) != 201 or not isinstance(tree, dict):
            raise DocassembleCompatibilityError(
                _github_error_message(tree, "GitHub could not create the package tree")
            )
        tree_sha = str(tree.get("sha") or "").strip()
        if not tree_sha:
            raise DocassembleCompatibilityError("GitHub did not return a package tree")

        commit_body: Dict[str, Any] = {
            "message": commit_message,
            "tree": tree_sha,
        }
        # Attribute the commit to the Weaver user the way the native publisher's
        # ``git config user.name``/``user.email`` did.  Without this every
        # commit made through a shared connection looks like the token owner.
        if author_email:
            commit_body["author"] = {
                "name": display_name,
                "email": author_email,
            }
            commit_body["committer"] = dict(commit_body["author"])
        if parent_sha:
            commit_body["parents"] = [parent_sha]
        report("Creating the commit.", 93)
        response, commit = _github_json_request(
            http, f"{repository_path}/git/commits", "POST", commit_body
        )
        if int(response.get("status", 0)) != 201 or not isinstance(commit, dict):
            raise DocassembleCompatibilityError(
                _github_error_message(commit, "GitHub could not create the commit")
            )
        commit_sha = str(commit.get("sha") or "").strip()
        if not commit_sha:
            raise DocassembleCompatibilityError("GitHub did not return a commit")

        report(f"Pointing {branch} at the new commit.", 97)
        if target_branch_exists:
            response, updated_ref = _github_json_request(
                http,
                ref_update_url,
                "PATCH",
                {"sha": commit_sha, "force": False},
            )
            expected_status = 200
        else:
            response, updated_ref = _github_json_request(
                http,
                f"{repository_path}/git/refs",
                "POST",
                {"ref": f"refs/heads/{branch}", "sha": commit_sha},
            )
            expected_status = 201
        if int(response.get("status", 0)) != expected_status:
            raise DocassembleCompatibilityError(
                _github_error_message(updated_ref, "GitHub could not update the branch")
            )
        result: Dict[str, Any] = {
            "sha": commit_sha,
            "branch": branch,
            "files": len(tree_entries),
        }
        if warnings:
            result["warnings"] = warnings
            result["skipped_workflows"] = skipped_workflows
            result["workflow_access"] = workflow_access
        return result
    finally:
        shutil.rmtree(package_directory, ignore_errors=True)


def json_response(payload: Any, status: int = 200) -> Response:
    response = jsonify(payload)
    response.status_code = status
    return response


def json_error(
    message: str,
    status: int,
    *,
    code: str,
    details: Optional[Dict[str, Any]] = None,
) -> Response:
    return json_response(
        {
            "success": False,
            "error": {
                "code": code,
                "message": message,
                "details": details or {},
            },
        },
        status,
    )
