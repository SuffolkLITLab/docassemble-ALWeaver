"""Round-trip helpers for graphical AssemblyLine interview settings.

AssemblyLine has two distinct setting families: publishing metadata stored in a
``metadata`` document, and exact-name Python variables normally defined in
``code`` blocks.  This module keeps that distinction explicit and writes the
latter in their existing source blocks, adding individual definitions only
when requested. Source locations and insertion snippets also support manual edits.
"""

from __future__ import annotations

import ast
import copy
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

import yaml

CODE_DOCUMENT_ID = "code or template blocks"
DOCS_URL = (
    "https://assemblyline.suffolklitlab.org/docs/components/AssemblyLine/"
    "magic_variables/"
)


# Where each value shows up and what else it affects.  The question-driven Weaver
# explained this as you filled each screen in; the graphical panel shows every
# setting at once, so the explanation has to travel with the control.
FIELD_HELP: Dict[str, str] = {
    # Form identity and publishing
    "title": (
        "The form's name. Shown on the interview's first screen, in the browser "
        "tab, and in listings such as CourtFormsOnline."
    ),
    "short title": (
        "A shorter name, up to about 25 characters, used where the full title "
        "does not fit."
    ),
    "description": (
        "Helps people find your form. It is used for metadata and listings and is "
        "not displayed inside the interview."
    ),
    "can_I_use_this_form": (
        "Explain when someone can and cannot use this form -- conditions such as "
        "age, county, or the status of their case."
    ),
    "before_you_start": (
        "What the user needs to gather or know before they begin. Shown on the "
        "introduction screen. Markdown lists and bullets work here."
    ),
    "when_you_are_finished": (
        "What the user should do after they finish. Used for metadata and to "
        "guide the next-steps document."
    ),
    "landing_page_url": (
        "A public page about this form. Used by publishing and indexing tools; "
        "not shown to the user inside the interview."
    ),
    "authors": "Credited as the authors of the interview in published metadata.",
    "LIST_topics": (
        "LIST/NSMI taxonomy codes, such as HO-00-00-00-00. Referral sites use "
        "these to categorise the form."
    ),
    "original_form": "URLs for the official published version of the paper form.",
    "jurisdiction": (
        "A jurisdiction code such as NAM-US-US+MA. Used by publishing tools to "
        "place the form geographically."
    ),
    "allowed_courts": (
        "Restricts the courts this form can be filed in. Leave empty to allow "
        "every court the server knows about."
    ),
    "typical_role": (
        "Whether the person filling this out normally starts the case or responds "
        "to one. AssemblyLine uses it to word party questions."
    ),
    "efiling_enabled": "Optional publishing metadata. Leave off if unknown.",
    "integrated_efiling": "Optional publishing metadata. Leave off if unknown.",
    "integrated_email_filing": "Optional publishing metadata. Leave off if unknown.",
    "requires_notarization": (
        "Optional publishing metadata: the finished document has to be notarized."
    ),
    "unlisted": (
        "Keeps the interview out of public listings. It stays reachable by direct "
        "link."
    ),
    "estimated_completion_minutes": (
        "How long most people take, in minutes. Shown to the user before they start."
    ),
    "estimated_completion_delta": (
        "The plus-or-minus range on that estimate, in minutes."
    ),
    # Organization and locale
    "AL_ORGANIZATION_TITLE": (
        "The organization named in the terms of use, reminder messages, and the "
        "interview footer."
    ),
    "AL_ORGANIZATION_HOMEPAGE": (
        "Linked from the download screen and the terms of use as the "
        "organization's home page."
    ),
    "AL_DEFAULT_COUNTRY": (
        "Sets which country's address format and state list address questions use."
    ),
    "AL_DEFAULT_STATE": (
        "Preselects the state or province in address questions. Leave empty to "
        "make the user choose."
    ),
    "AL_DEFAULT_LANGUAGE": (
        "The language generated documents are written in. Separate from the "
        "interview's own language switching."
    ),
    "AL_DEFAULT_OVERFLOW_MESSAGE": (
        "Printed in a PDF field when the answer is too long for the space, "
        "pointing the reader at the addendum."
    ),
    # Interview behavior
    "al_form_type": (
        "Drives party wording, the next-steps document, and whether AssemblyLine "
        "asks court-related questions."
    ),
    "user_ask_role": (
        "Whether the user is treated as the party who started the case. Set it to "
        "unknown to have AssemblyLine ask."
    ),
    "al_person_answering": (
        "Whether the person at the keyboard is the litigant or someone helping "
        "them. Changes first- and third-person wording throughout."
    ),
    "al_form_requires_digital_signature": (
        "Adds the signature flow before the download screen. Turn it off for "
        "forms that are signed on paper."
    ),
    "al_typed_signature_prefix": (
        "Printed before a typed signature, for example /s/ Jane Doe."
    ),
    "al_typed_signature_font": (
        "The font a typed signature is rendered in. Leave empty for the "
        "AssemblyLine default."
    ),
    "speak_text": (
        "Shows the read-aloud control in the navigation bar. Needs a "
        "text-to-speech service configured on the server."
    ),
    # Languages
    "enable_al_language": (
        "Shows AssemblyLine's language switcher. Only useful once you have "
        "translations for the interview."
    ),
    "al_user_default_language": "The language the interview opens in.",
    "al_interview_languages": (
        "The languages offered in the switcher, as two-letter codes."
    ),
    # Repository and feedback
    "github_repo_name": (
        "The repository this package lives in. Used by the in-interview feedback "
        "form to file issues in the right place."
    ),
    "github_user": "The GitHub owner or organization for that repository.",
    # Next steps
    "al_next_steps_enabled": (
        "Includes the next-steps document in the download bundle. Turning it off "
        "keeps the file so you can turn it back on later."
    ),
    "al_next_steps_document_title": (
        "What the next-steps document calls the thing the user just made, for "
        'example "form" or "motion".'
    ),
    "al_next_steps_document_purpose": (
        "What the next-steps document calls what the user is asking for, for "
        'example "request" or "appeal".'
    ),
    "al_next_steps_help_organization": (
        "The organization the next-steps document tells the user to contact."
    ),
    "al_next_steps_help_url": "Where the next-steps document sends the user for help.",
    "al_next_steps_generate_qr_code": (
        "Prints a QR code in the next-steps document linking back to the interview."
    ),
    "al_next_steps_what_happens_next": (
        "The next-steps section describing what happens after the form is filed."
    ),
    "al_next_steps_what_can_decision_maker_do": (
        "The next-steps section describing the decisions a judge or clerk can make."
    ),
    "al_next_steps_what_happens_if_i_win": (
        "The next-steps section describing what follows if the request is granted."
    ),
}


# Settings AssemblyLine also resolves server-wide.  Writing one here overrides the
# server for this interview only, which the panel has to say out loud.
# The value is the Docassemble configuration key, or None when the fallback is an
# AssemblyLine literal rather than something in the server configuration.
SERVER_DEFAULTS: Dict[str, Optional[str]] = {
    "AL_ORGANIZATION_TITLE": "appname",
    "AL_ORGANIZATION_HOMEPAGE": "app homepage",
    "AL_DEFAULT_COUNTRY": None,
    "AL_DEFAULT_STATE": None,
    "AL_DEFAULT_LANGUAGE": None,
    "AL_DEFAULT_OVERFLOW_MESSAGE": None,
}

# What AssemblyLine falls back to when neither the interview nor the server sets
# the value (al_settings.yml).
ASSEMBLY_LINE_FALLBACKS: Dict[str, str] = {
    "AL_ORGANIZATION_TITLE": "docassemble",
    "AL_ORGANIZATION_HOMEPAGE": "https://courtformsonline.org",
    "AL_DEFAULT_COUNTRY": "US",
    "AL_DEFAULT_LANGUAGE": "en",
    "AL_DEFAULT_OVERFLOW_MESSAGE": "...",
}


def _field(
    key: str,
    label: str,
    kind: str = "text",
    default: Any = "",
    **kwargs: Any,
) -> Dict[str, Any]:
    result = {"key": key, "label": label, "kind": kind, "default": default}
    result.update(kwargs)
    result.setdefault("help", FIELD_HELP.get(key, ""))
    if key in SERVER_DEFAULTS:
        result.setdefault("server_default_key", SERVER_DEFAULTS[key])
        result.setdefault("has_server_default", True)
        if key in ASSEMBLY_LINE_FALLBACKS:
            result.setdefault("assembly_line_fallback", ASSEMBLY_LINE_FALLBACKS[key])
    return result


SETTINGS_SCHEMA: List[Dict[str, Any]] = [
    {
        "id": "identity",
        "label": "Form identity and publishing",
        "fields": [
            _field("title", "Title", scope="metadata", pair="title"),
            _field("short title", "Short title", scope="metadata", pair="title"),
            _field("description", "Description", "area", scope="metadata"),
            _field(
                "can_I_use_this_form",
                "Who can use this form?",
                "area",
                scope="metadata",
            ),
            _field("before_you_start", "Before you start", "area", scope="metadata"),
            _field(
                "when_you_are_finished",
                "When you are finished",
                "area",
                scope="metadata",
            ),
            _field(
                "landing_page_url", "Public landing page URL", "url", scope="metadata"
            ),
            _field("authors", "Authors", "list", [], scope="metadata"),
            _field("LIST_topics", "LIST topics", "list", [], scope="metadata"),
            _field("original_form", "Original form URLs", "list", [], scope="metadata"),
            _field("jurisdiction", "Jurisdiction code", scope="metadata"),
            _field("allowed_courts", "Allowed courts", "list", [], scope="both"),
            _field(
                "typical_role",
                "Typical user role",
                "choice",
                "unknown",
                scope="metadata",
                choices=["plaintiff", "defendant", "unknown", "na"],
            ),
            _field(
                "efiling_enabled",
                "E-filing enabled",
                "boolean",
                False,
                scope="metadata",
            ),
            _field(
                "integrated_efiling",
                "Integrated e-filing",
                "boolean",
                False,
                scope="metadata",
            ),
            _field(
                "integrated_email_filing",
                "Integrated email filing",
                "boolean",
                False,
                scope="metadata",
            ),
            _field(
                "requires_notarization",
                "Requires notarization",
                "boolean",
                False,
                scope="metadata",
            ),
            _field(
                "unlisted",
                "Keep interview unlisted",
                "boolean",
                False,
                scope="metadata",
            ),
            _field(
                "estimated_completion_minutes",
                "Estimated completion minutes",
                "integer",
                10,
                scope="metadata",
                pair="timing",
            ),
            _field(
                "estimated_completion_delta",
                "Estimate plus or minus",
                "integer",
                5,
                scope="metadata",
                pair="timing",
            ),
        ],
    },
    {
        "id": "organization",
        "label": "Organization and locale",
        "fields": [
            _field("AL_ORGANIZATION_TITLE", "Organization title"),
            _field("AL_ORGANIZATION_HOMEPAGE", "Organization homepage", "url"),
            _field(
                "AL_DEFAULT_COUNTRY", "Default country", default="US", pair="locale"
            ),
            _field("AL_DEFAULT_STATE", "Default state or province", pair="locale"),
            _field("AL_DEFAULT_LANGUAGE", "Default document language", default="en"),
            _field(
                "AL_DEFAULT_OVERFLOW_MESSAGE", "PDF overflow message", default="..."
            ),
        ],
    },
    {
        "id": "interview",
        "label": "Interview behavior",
        "fields": [
            _field(
                "al_form_type",
                "Form type",
                "choice",
                "other",
                choices=[
                    "starts_case",
                    "existing_case",
                    "appeal",
                    "other_form",
                    "letter",
                    "other",
                ],
            ),
            _field(
                "user_ask_role",
                "User role",
                "choice",
                "unknown",
                choices=["plaintiff", "defendant", "unknown"],
            ),
            _field(
                "al_person_answering",
                "Person answering",
                "choice",
                "user",
                choices=["user", "attorney", "advocate", "other"],
            ),
            _field(
                "al_form_requires_digital_signature",
                "Require a digital signature",
                "boolean",
                False,
            ),
            _field(
                "al_typed_signature_prefix", "Typed-signature prefix", default="/s/"
            ),
            _field("al_typed_signature_font", "Typed-signature font"),
            _field("speak_text", "Enable read-aloud control", "boolean", True),
        ],
    },
    {
        "id": "language",
        "label": "Languages",
        "fields": [
            _field(
                "enable_al_language",
                "Enable AssemblyLine language switching",
                "boolean",
                True,
            ),
            _field("al_user_default_language", "Default user language", default="en"),
            _field("al_interview_languages", "Supported languages", "list", ["en"]),
        ],
    },
    {
        "id": "repository",
        "label": "Repository and feedback",
        "fields": [
            _field("github_repo_name", "GitHub repository name", pair="github"),
            _field("github_user", "GitHub owner", pair="github"),
        ],
    },
    {
        "id": "next_steps",
        "label": "Next steps document",
        "fields": [
            _field("al_next_steps_enabled", "Include next steps", "boolean", True),
            _field(
                "al_next_steps_document_title",
                "Document name",
                default="form",
                pair="document_names",
            ),
            _field(
                "al_next_steps_document_purpose",
                "Request name",
                default="request",
                pair="document_names",
            ),
            _field("al_next_steps_help_organization", "Help organization", pair="help"),
            _field("al_next_steps_help_url", "Help URL", "url", pair="help"),
            _field("al_next_steps_generate_qr_code", "Add a QR code", "boolean", False),
            _field("al_next_steps_what_happens_next", "What happens next", "area"),
            _field(
                "al_next_steps_what_can_decision_maker_do",
                "What the decision maker can do",
                "area",
            ),
            _field(
                "al_next_steps_what_happens_if_i_win",
                "What happens if the request is granted",
                "area",
            ),
        ],
    },
    {
        "id": "advanced",
        "label": "Advanced and derived variables",
        "readonly": True,
        "notes": [
            "al_logo is an object backed by a file; edit it in Objects and Static files.",
            "addresses_to_search is executable court-routing logic; edit its code block directly.",
            "al_intro_screen is an interview-order event, not metadata.",
            "al_user_bundle, al_court_bundle, signature_fields, and trial_court are runtime structure.",
            "user_role and user_started_case are derived from al_form_type and user_ask_role.",
            "users and other_parties are AssemblyLine objects and should be edited in the object/screen tools.",
            "al_menu_items_custom_items may contain dynamic code; edit its data block directly.",
            "Server-wide AssemblyLine configuration is intentionally not editable here.",
        ],
        "fields": [],
    },
]


CODE_FIELDS = {
    field["key"]: field
    for section in SETTINGS_SCHEMA
    for field in section.get("fields", [])
    if field.get("scope") in {None, "both"}
}
METADATA_FIELDS = {
    field["key"]: field
    for section in SETTINGS_SCHEMA
    for field in section.get("fields", [])
    if field.get("scope") in {"metadata", "both"}
}


METADATA_DOCUMENT_ID = "metadata"

# What each kind of setting is, in one place, so the panel can explain itself
# rather than assuming the author already knows the difference.
PANEL_EXPLAINER = (
    "AssemblyLine reads two different kinds of setting, and both normally live "
    "in YAML you edit by hand. Publishing metadata -- title, description, "
    "jurisdiction, topics -- sits in the interview's metadata block and tells "
    "listing sites such as CourtFormsOnline what this form is. Predefined "
    "variables -- names like al_form_type or AL_DEFAULT_STATE -- have a special "
    "meaning to AssemblyLine and change how your interview looks and behaves. "
    "This page gathers both in one place, shows each one's exact name, and "
    "writes them back to the blocks named on each section."
)

_DOCUMENT_DESCRIPTIONS = {
    METADATA_DOCUMENT_ID: (
        "the interview's metadata block, read by AssemblyLine and by publishing "
        "sites"
    ),
    CODE_DOCUMENT_ID: (
        "existing code or template blocks, edited in place; missing settings get "
        "individual blocks"
    ),
}


def _section_documents(section: Mapping[str, Any]) -> List[Dict[str, str]]:
    """Name the YAML documents a section's values are written to.

    Derived from the fields' own scopes rather than written out by hand, so it
    cannot drift when a field moves between metadata and code.
    """
    documents: List[Dict[str, str]] = []
    scopes = {field.get("scope") for field in section.get("fields", [])}
    if scopes & {"metadata", "both"}:
        documents.append(
            {
                "id": METADATA_DOCUMENT_ID,
                "kind": "metadata",
                "description": _DOCUMENT_DESCRIPTIONS[METADATA_DOCUMENT_ID],
            }
        )
    if scopes & {None, "both"}:
        documents.append(
            {
                "id": CODE_DOCUMENT_ID,
                "kind": "code",
                "description": _DOCUMENT_DESCRIPTIONS[CODE_DOCUMENT_ID],
            }
        )
    return documents


for _section in SETTINGS_SCHEMA:
    _section["documents"] = _section_documents(_section)
del _section


_SEPARATOR_RE = re.compile(r"(?m)^---[ \t]*(?:#[^\r\n]*)?(?:\r?\n|$)")


def _documents(source: str) -> List[Tuple[int, int, str]]:
    result: List[Tuple[int, int, str]] = []
    start = 0
    for match in _SEPARATOR_RE.finditer(source):
        result.append((start, match.start(), source[start : match.start()]))
        start = match.end()
    result.append((start, len(source), source[start:]))
    return result


def _code_scalar_span(body: str) -> Optional[Tuple[int, int]]:
    """The exact source range of a block's ``code:`` scalar, header included."""
    try:
        root = yaml.compose(body)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None
    for key_node, value_node in root.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.value == "code"
            and isinstance(value_node, yaml.ScalarNode)
        ):
            return value_node.start_mark.index, value_node.end_mark.index
    return None


def _patch_code_scalar(original: str, key: str, rendered: str) -> str:
    """Patch only an AST value's physical bytes inside a YAML literal scalar."""
    if not original.startswith("|"):
        raise ValueError("Edit this setting directly in its code block")
    code = yaml.safe_load("code: " + original)["code"]
    tree = ast.parse(code)
    lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", original)
    code_lines = re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+", code)
    # The YAML header occupies line zero; Python line numbers begin at one.
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if not any(
            isinstance(target, ast.Name) and target.id == key for target in targets
        ):
            continue
        value = node.value
        if value is None or value.end_lineno is None or value.end_col_offset is None:
            break

        def offset(line_number: int, byte_column: int) -> int:
            decoded = code_lines[line_number - 1].rstrip("\r\n")
            physical = lines[line_number].rstrip("\r\n")
            indent = len(physical) - len(decoded)
            column = len(decoded.encode("utf-8")[:byte_column].decode("utf-8"))
            return sum(len(line) for line in lines[:line_number]) + indent + column

        start = offset(value.lineno, value.col_offset)
        end = offset(value.end_lineno, value.end_col_offset)
        return original[:start] + rendered + original[end:]
    raise ValueError(f"Could not locate assignment for {key}")


def _update_code(body: str, key: str, value: Any) -> str:
    """Edit the known definition's value within its document."""
    span = _code_scalar_span(body)
    if span is None:
        raise ValueError(f"Could not locate code for {key}")
    start, end = span
    return (
        body[:start]
        + _patch_code_scalar(body[start:end], key, repr(value))
        + body[end:]
    )


def _metadata(source: str) -> Tuple[Dict[str, Any], Optional[Tuple[int, int, str]]]:
    for start, end, body in _documents(source):
        try:
            parsed = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("metadata"), dict):
            return dict(parsed["metadata"]), (start, end, body)
    return {}, None


def read_settings(source: str) -> Dict[str, Any]:
    """Read metadata and supported literal assignments from an interview."""
    values: Dict[str, Any] = {
        key: copy.deepcopy(field.get("default"))
        for key, field in {**METADATA_FIELDS, **CODE_FIELDS}.items()
    }
    metadata, _location = _metadata(source)
    for key in METADATA_FIELDS:
        if key in metadata:
            values[key] = metadata[key]

    sources: Dict[str, str] = {}
    # Settings the interview works out at runtime rather than storing a value
    # for. The panel shows these read-only: it has no value it could safely
    # write, and the author's expression is the real answer.
    computed: Dict[str, str] = {}
    inventory = setting_inventory(source)
    for key, entries in inventory.items():
        if not entries:
            continue
        entry = entries[-1]
        values[key] = entry["value"]
        sources[key] = entry["block_id"]
        if not all(item["editable"] for item in entries):
            computed[key] = entry["block_id"]

    # Earlier generated shells read text from YAML. New documents store
    # those sections directly in Word, so only offer existing text settings.
    schema = copy.deepcopy(SETTINGS_SCHEMA)
    section = next(item for item in schema if item["id"] == "next_steps")
    legacy_keys = {field["key"] for field in section["fields"]} - {
        "al_next_steps_enabled"
    }
    hidden = legacy_keys - sources.keys()
    section["fields"] = [
        field for field in section["fields"] if field["key"] not in hidden
    ]
    for key in hidden:
        values.pop(key)

    return {
        "schema": schema,
        "legacy_next_steps": bool(legacy_keys & sources.keys()),
        "values": values,
        "sources": sources,
        "computed": computed,
        "inventory": inventory,
        "missing": [
            {
                "key": key,
                "kind": "code",
                "source": _setting_block(key, field["default"]),
            }
            for key, field in CODE_FIELDS.items()
            if not inventory[key] and key not in hidden
        ],
        "docs_url": DOCS_URL,
        "explainer": PANEL_EXPLAINER,
        "metadata_document_id": METADATA_DOCUMENT_ID,
    }


def _coerce_value(field: Mapping[str, Any], value: Any) -> Any:
    kind = field.get("kind")
    if kind == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"{field['label']} must be true or false")
    elif kind == "integer":
        if value is None or (isinstance(value, str) and not value.strip()):
            return ""
        if isinstance(value, bool):
            raise ValueError(f"{field['label']} must be an integer")
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field['label']} must be an integer") from exc
    elif kind == "list":
        if isinstance(value, str):
            value = [line.strip() for line in value.splitlines() if line.strip()]
        if not isinstance(value, list):
            raise ValueError(f"{field['label']} must be a list")
    elif kind == "choice":
        value = str(value or "")
        if value not in field.get("choices", []):
            raise ValueError(f"{field['label']} has an unsupported value")
    else:
        value = str(value or "")
    return value


def _setting_block(key: str, value: Any) -> str:
    """A standalone definition, also offered in the missing-setting inventory."""
    return f"id: {key}\ninitial: True\ncode: |\n  {key} = {value!r}\n"


def _insert_block(source: str, block: str) -> str:
    newline = "\r\n" if "\r\n" in source else "\n"
    block = block.replace("\n", newline)
    for start, _end, body in _documents(source):
        try:
            parsed = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        if isinstance(parsed, dict) and parsed.get("mandatory") is True:
            return source[:start] + block + "---" + newline + source[start:]
    prefix = source
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += newline
    if prefix and _documents(prefix)[-1][2].strip():
        prefix += "---" + newline
    return prefix + block


def _literal_template(content: Any) -> bool:
    """Whether a template contains text rather than executable Mako syntax."""
    return (
        isinstance(content, str)
        and not any(token in content for token in ("${", "<%"))
        and not re.search(r"(?m)^\s*(?:%|##)", content)
    )


def _module_assignments(tree: ast.AST) -> List[ast.AST]:
    """Assignments in module scope, including conditional suites, in source order."""
    nodes: List[ast.AST] = []

    def visit(node: ast.AST) -> None:
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            nodes.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return sorted(
        nodes,
        key=lambda node: (getattr(node, "lineno", 0), getattr(node, "col_offset", 0)),
    )


def setting_inventory(source: str) -> Dict[str, List[Dict[str, Any]]]:
    """Locate definitions, including ones requiring manual edits.

    Offsets refer to the submitted source, including files with anonymous or
    duplicate block IDs. Nested, shared and duplicate assignments are read-only.
    """
    found: Dict[str, List[Dict[str, Any]]] = {key: [] for key in CODE_FIELDS}
    for start, end, body in _documents(source):
        try:
            parsed = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        if not isinstance(parsed, dict):
            continue
        base = {
            "start": start,
            "end": end,
            "block_id": str(parsed.get("id") or parsed.get("template") or "code block"),
        }
        unrestricted = not any(
            key in parsed
            for key in ("if", "generic object", "language", "validation code")
        )
        template = parsed.get("template")
        if isinstance(template, str) and template in found:
            content = parsed.get("content")
            editable = (
                unrestricted
                and _literal_template(content)
                and not any(
                    isinstance(token, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken))
                    for token in yaml.scan(body)
                )
                and CODE_FIELDS[template].get("kind") in {"text", "url"}
                and not any(key in parsed for key in ("subject", "target"))
            )
            if not isinstance(content, str):
                content = str(content)
            found[template].append(
                {**base, "kind": "template", "editable": editable, "value": content}
            )
        code = parsed.get("code")
        if not isinstance(code, str):
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        span = _code_scalar_span(body)
        # YAML treats these as line boundaries but Python does not; their
        # de-indentation cannot use the ordinary Python-to-YAML line mapping.
        literal_scalar = bool(
            span
            and body[span[0] : span[1]].startswith("|")
            and not any(char in code for char in ("\u2028", "\u2029", "\x85"))
        )
        for node in _module_assignments(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                continue
            if node.value is None:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = {
                n.id
                for target in targets
                for n in ast.walk(target)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            }
            for key in names & found.keys():
                try:
                    value = ast.literal_eval(node.value)
                    if json.loads(json.dumps(value, allow_nan=False)) != value:
                        raise ValueError("The literal is not JSON-compatible")
                    literal = True
                except (ValueError, TypeError):
                    value = ast.get_source_segment(code, node.value) or ""
                    literal = False
                editable = (
                    unrestricted
                    and literal
                    and literal_scalar
                    and node in tree.body
                    and len(targets) == 1
                    and isinstance(targets[0], ast.Name)
                    and not isinstance(node, ast.AugAssign)
                )
                found[key].append(
                    {**base, "kind": "code", "editable": editable, "value": value}
                )
    for entries in found.values():
        if len(entries) > 1:
            for entry in entries:
                entry["editable"] = False
    return found


def _update_template(body: str, value: str) -> str:
    if not _literal_template(value):
        raise ValueError("Edit dynamic Mako content directly in the template source")
    root = yaml.compose(body)
    newline = "\r\n" if "\r\n" in body else "\n"
    if not isinstance(root, yaml.MappingNode):
        raise ValueError("Template content could not be located")
    for key, node in root.value:
        if key.value != "content":
            continue
        fragment = body[node.start_mark.index : node.end_mark.index]
        rendered = _metadata_value_fragment(
            value,
            value_node=node,
            original_fragment=fragment,
            key_indent=key.start_mark.column,
            newline=newline,
        )
        # Spaces at the end of a block scalar belong to its old value.
        # Retain the physical line breaks separating the following YAML.
        rendered += fragment[len(fragment.rstrip("\r\n")) :]
        updated = body[: node.start_mark.index] + rendered + body[node.end_mark.index :]
        return updated
    raise ValueError("Template content could not be located")


def _yaml_scalar(value: Any) -> str:
    """Serialize one scalar without PyYAML's document-end marker."""
    rendered = yaml.safe_dump(
        value,
        allow_unicode=True,
        default_flow_style=True,
        width=10_000,
    ).strip()
    if rendered.endswith("\n..."):
        rendered = rendered[:-4]
    elif rendered == "...":
        rendered = "''"
    return rendered


def _literal_block_value(
    value: str,
    *,
    content_indent: int,
    newline: str,
    original_fragment: str = "",
) -> str:
    """Render text as a literal block, retaining an existing chomping marker."""
    header_match = re.match(r"^([|>][^\r\n]*)", original_fragment)
    if header_match:
        header = "|" + header_match.group(1)[1:]
    else:
        header = "|" if value.endswith(("\n", "\r")) else "|-"
    normalized = value.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    if not normalized:
        return header
    indentation = " " * content_indent
    return (
        header
        + newline
        + newline.join(
            indentation + line if line else "" for line in normalized.split("\n")
        )
    )


def _metadata_value_fragment(
    value: Any,
    *,
    value_node: Optional[yaml.Node],
    original_fragment: str,
    key_indent: int,
    newline: str,
) -> str:
    """Serialize one changed value while favoring readable literal text."""
    existing_block = isinstance(value_node, yaml.ScalarNode) and value_node.style in {
        "|",
        ">",
    }
    if isinstance(value, str) and (existing_block or "\n" in value or "\r" in value):
        return _literal_block_value(
            value,
            content_indent=key_indent + 2,
            newline=newline,
            original_fragment=original_fragment,
        )
    if isinstance(value, list):
        if not value:
            return "[]"
        indentation = " " * (key_indent + 2)
        items: List[str] = []
        for item in value:
            if isinstance(item, str) and ("\n" in item or "\r" in item):
                literal = _literal_block_value(
                    item,
                    content_indent=key_indent + 4,
                    newline=newline,
                )
                items.append("- " + literal)
            else:
                items.append("- " + _yaml_scalar(item))
        if isinstance(value_node, yaml.SequenceNode) and not value_node.flow_style:
            return items[0] + "".join(
                newline + indentation + item for item in items[1:]
            )
        return newline + newline.join(indentation + item for item in items)
    return _yaml_scalar(value)


def _metadata_mapping_node(body: str) -> Optional[yaml.MappingNode]:
    try:
        root = yaml.compose(body)
    except yaml.YAMLError:
        return None
    if not isinstance(root, yaml.MappingNode):
        return None
    for key_node, value_node in root.value:
        if (
            isinstance(key_node, yaml.ScalarNode)
            and key_node.value == "metadata"
            and isinstance(value_node, yaml.MappingNode)
        ):
            return value_node
    return None


def _update_metadata(source: str, updates: Mapping[str, Any]) -> str:
    """Patch changed metadata values without re-serializing the document."""
    _metadata_values, location = _metadata(source)
    if location is None:
        block = (
            "metadata:\n"
            + "\n".join(
                "  "
                + key
                + ": "
                + _metadata_value_fragment(
                    value,
                    value_node=None,
                    original_fragment="",
                    key_indent=2,
                    newline="\n",
                )
                for key, value in updates.items()
            )
            + "\n"
        )
        return _insert_block(source, block)
    start, end, body = location
    metadata_node = _metadata_mapping_node(body)
    if metadata_node is None:
        raise ValueError("The metadata mapping could not be edited safely")
    newline = "\r\n" if "\r\n" in body else "\n"
    existing: Dict[str, Tuple[yaml.Node, yaml.Node]] = {}
    for key_node, value_node in metadata_node.value:
        if not isinstance(key_node, yaml.ScalarNode) or key_node.value in existing:
            raise ValueError("The metadata mapping contains unsupported duplicate keys")
        existing[str(key_node.value)] = (key_node, value_node)

    operations: List[Tuple[int, int, str]] = []
    missing: List[Tuple[str, Any]] = []
    for key, value in updates.items():
        if key not in existing:
            missing.append((key, value))
            continue
        key_node, value_node = existing[key]
        value_start = value_node.start_mark.index
        value_end = value_node.end_mark.index
        if (
            isinstance(value_node, yaml.SequenceNode)
            and not value_node.flow_style
            and value_node.value
        ):
            # A block sequence's node ends where the *next* token begins, so it
            # swallows any comment or blank line sitting between this value and
            # the key below it. The last item's own end is where the value
            # really stops. Scalars and block scalars already end accurately.
            value_end = value_node.value[-1].end_mark.index
        fragment = body[value_start:value_end]
        replacement = _metadata_value_fragment(
            value,
            value_node=value_node,
            original_fragment=fragment,
            key_indent=key_node.start_mark.column,
            newline=newline,
        )
        # PyYAML ends a block value's node after the newline *and* the
        # indentation of whatever comes next, so that run is layout rather than
        # value. `_metadata_value_fragment` only ever returns content, so the
        # run has to be carried over: without it a multi-line value -- a list
        # with more than one item, or a literal block -- swallows the key that
        # follows it onto its own last line.
        trailing_layout = fragment[len(fragment.rstrip(" \t\r\n")) :]
        if trailing_layout and not replacement.endswith(trailing_layout):
            replacement += trailing_layout
        operations.append((value_start, value_end, replacement))

    if missing:
        key_indent = (
            metadata_node.value[0][0].start_mark.column
            if metadata_node.value
            else metadata_node.start_mark.column
        )
        insertion_at = len(body.rstrip("\r\n"))
        addition_lines: List[str] = []
        for key, value in missing:
            fragment = _metadata_value_fragment(
                value,
                value_node=None,
                original_fragment="",
                key_indent=key_indent,
                newline=newline,
            )
            separator = "" if fragment.startswith(newline) else " "
            addition_lines.append(" " * key_indent + key + ":" + separator + fragment)
        prefix = (
            ""
            if insertion_at == 0 or body[:insertion_at].endswith(("\n", "\r"))
            else newline
        )
        operations.append(
            (insertion_at, insertion_at, prefix + newline.join(addition_lines))
        )

    updated_body = body
    for operation_start, operation_end, replacement in sorted(
        operations, key=lambda item: item[0], reverse=True
    ):
        updated_body = (
            updated_body[:operation_start] + replacement + updated_body[operation_end:]
        )

    # Refuse a patch that does not round-trip to the submitted values.
    parsed = yaml.safe_load(updated_body)
    parsed_metadata = parsed.get("metadata") if isinstance(parsed, dict) else None
    if not isinstance(parsed_metadata, dict):
        raise ValueError("The metadata mapping could not be edited safely")
    for key, value in updates.items():
        parsed_value = parsed_metadata.get(key)
        if isinstance(value, str) and isinstance(parsed_value, str):
            if parsed_value.rstrip("\r\n") != value.rstrip("\r\n"):
                raise ValueError(f"Metadata value {key!r} did not round-trip safely")
        elif parsed_value != value:
            raise ValueError(f"Metadata value {key!r} did not round-trip safely")
    return source[:start] + updated_body + source[end:]


def update_settings(source: str, submitted: Mapping[str, Any]) -> str:
    """Update supported settings, preserving every unrelated YAML document."""
    if not isinstance(submitted, Mapping):
        raise ValueError("settings must be an object")
    unknown = set(submitted) - set(METADATA_FIELDS) - set(CODE_FIELDS)
    if unknown:
        raise ValueError("Unsupported settings: " + ", ".join(sorted(unknown)))

    settings = read_settings(source)
    current = settings["values"]
    if set(submitted) - current.keys():
        raise ValueError("Edit next steps text directly in the Word document")
    computed: Dict[str, str] = settings["computed"]
    metadata_updates: Dict[str, Any] = {}
    code_updates: Dict[str, Any] = {}
    for key, raw_value in submitted.items():
        if key in computed:
            # The interview computes this one. There is no value the panel could
            # write that would not replace the author's expression, and the
            # control is read-only for exactly that reason, so anything that
            # arrives for it is ignored rather than validated.
            continue
        field = METADATA_FIELDS.get(key) or CODE_FIELDS[key]
        value = _coerce_value(field, raw_value)
        if key in METADATA_FIELDS and value != current.get(key):
            metadata_updates[key] = value
        if key in CODE_FIELDS and value != current.get(key):
            code_updates[key] = value

    # Inventory spans all refer to the original source. Group edits by document
    # and apply from the end so changing one block cannot invalidate another.
    documents: Dict[Tuple[int, int], List[Tuple[str, Any, str]]] = {}
    missing: List[str] = []
    for key in sorted(code_updates):
        entries = settings["inventory"][key]
        if not entries:
            missing.append(key)
            continue
        entry = entries[0]
        documents.setdefault((entry["start"], entry["end"]), []).append(
            (key, code_updates[key], entry["kind"])
        )

    updated = source
    for (start, end), changes in sorted(documents.items(), reverse=True):
        body = source[start:end]
        for key, value, kind in changes:
            body = (
                _update_template(body, value)
                if kind == "template"
                else _update_code(body, key, value)
            )
        # Verify the whole edited block once, including multiple changed values.
        inventory = setting_inventory(body)
        for key, value, kind in changes:
            actual = inventory[key][0]["value"] if inventory[key] else None
            if kind == "template" and isinstance(actual, str):
                actual, value = actual.rstrip("\r\n"), value.rstrip("\r\n")
            if actual != value:
                raise ValueError(f"Setting {key} did not round-trip safely")
        updated = updated[:start] + body + updated[end:]

    if metadata_updates:
        updated = _update_metadata(updated, metadata_updates)
    for key in missing:
        updated = _insert_block(updated, _setting_block(key, code_updates[key]))
    return updated
