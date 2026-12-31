from .custom_values import (
    get_full_dep_details,
    get_matching_deps,
    get_output_mako_package_and_path,
    get_pypi_deps_from_choices,
    get_yml_deps_from_choices,
)
from .generator_constants import generator_constants
from .question_library import baseline_question_specs, singular_label
from .field_grouping import (
    FILLER_NAME_WORDS,
    group_fields_into_screens,
    unique_titles,
)
from .name_datatypes import datatype_from_name, label_calls_for_area
from .pdf_layout import fields_after_a_dollar_sign, pdf_text
from .titles import title_from_filename
from .plain_language import (
    PLAIN_LANGUAGE_GUIDANCE,
    flags_by_text,
    is_filler_subquestion,
    plain_language_flags,
)
from .repeated_rows import MONEY_ATTRIBUTES, find_row_families, row_family_yaml
from .llm_structure import STRUCTURE_PROMPT, validated_proposals
from .review_screen import build_review_entries, table_edit_attributes
from .project_filenames import safe_project_filename, unique_project_filenames
from .validate_template_files import matching_reserved_names, has_fields
from collections import defaultdict
from dataclasses import field, replace
from docassemble.base.util import (
    bold,
    comma_list,
    comma_and_list,
    current_context,
    DADict,
    DAEmpty,
    DAFile,
    DAFileCollection,
    DAFileList,
    DAList,
    DAObject,
    DAStaticFile,
    get_config,
    log,
    path_and_mimetype,
    pdf_concatenate,
    space_to_underscore,
    user_info,
    user_logged_in,
)
from docx2python import docx2python
from enum import Enum
from functools import lru_cache
import concurrent.futures
import contextvars
from itertools import zip_longest, chain
from pdfminer.high_level import extract_text
from pdfminer.pdfparser import PDFSyntaxError
from pdfminer.psparser import PSEOF
from pikepdf import Pdf
from typing import (
    Any,
    Callable,
    Container,
    Dict,
    List,
    NotRequired,
    Mapping,
    MutableMapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
    Iterable,
    Iterator,
    Literal,
    NamedTuple,
    TypedDict,
    cast,
)
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse
from zipfile import BadZipFile
import ast
import copy
import datetime
import docassemble.base.functions
import docassemble.base.parse
import docassemble.base.pdftk
import formfyxer
import importlib
import json
import html
import keyword
import mako.runtime
import mako.template
import more_itertools
import os
import re
import shutil
import io
import tempfile
import threading
import time
import uuid
import zipfile
import ipaddress
import socket
from dataclasses import dataclass
import pycountry
import yaml
from urllib.error import HTTPError
from urllib.request import urlopen

mako.runtime.UNDEFINED = DAEmpty()


TypeType = type(type(None))
_PROMPTS_CACHE: Optional[Dict[str, Any]] = None


@dataclass
class WeaverGenerationResult:
    yaml_text: str
    yaml_path: Optional[str] = None
    package_zip_path: Optional[str] = None
    template_paths: List[str] = field(default_factory=list)
    #: The filename each woven template ended up with, in bundle order. These
    #: are the names the generated YAML refers to, and they can differ from the
    #: names handed in when two templates arrived sharing one.
    template_names: List[str] = field(default_factory=list)
    #: `(old name, new name)` for the PDF fields renaming would improve, across
    #: every template. Only applied when `normalize_field_names` was asked for;
    #: reported either way so a caller can show them and offer to run again.
    suggested_renames: List[Tuple[str, str]] = field(default_factory=list)
    #: Whether `suggested_renames` were written into the templates
    renames_applied: bool = False
    #: The same renames, broken down by the template filename they came from.
    suggested_renames_by_template: Dict[str, List[Tuple[str, str]]] = field(
        default_factory=dict
    )
    #: Template filename -> path of the rewritten copy, for each template whose
    #: fields were actually renamed. The generated YAML refers to the new field
    #: names, so a caller that keeps the templates has to keep *these* files,
    #: not the originals it handed in.
    normalized_template_paths: Dict[str, str] = field(default_factory=dict)
    #: Author-facing warnings found while combining the uploaded templates.
    warnings: List[str] = field(default_factory=list)


@dataclass
class TemplateInput:
    """One template to weave into a generated interview.

    Attributes:
        path (str): where the file is on disk.
        exact_name (Optional[str]): the filename the template should keep in the
            generated package. Defaults to the basename of ``path``.
    """

    path: str
    exact_name: Optional[str] = None


class _StructureRequest(NamedTuple):
    """A structure question to the model, and what its answer is checked against."""

    response: "concurrent.futures.Future[Any]"
    context_text: str
    fields: Dict[str, Dict[str, Any]]


@lru_cache(maxsize=1)
def _background_calls() -> concurrent.futures.ThreadPoolExecutor:
    """Threads for model calls that run while other drafting goes on."""
    return concurrent.futures.ThreadPoolExecutor(
        max_workers=4, thread_name_prefix="alweaver-llm"
    )


@dataclass
class WeaverInterviewArtifacts:
    yaml_text: str
    yaml_file: Any
    package_file: Optional[Any] = None
    pronoun_template_copies: Dict[str, str] = field(default_factory=dict)
    """Templates rewritten to print `list_pronouns()`, by filename; see
    :func:`docx_with_listed_pronouns`. The package holds these copies."""


class _BareName(str):
    """A `.using()` argument that names a class, so it renders without quotes."""

    def __repr__(self) -> str:
        return str(self)


# `name['key']` or `name['key'].attribute`: a lookup in a dictionary of answers
STRING_KEYED_VARIABLE = re.compile(r"^([A-Za-z_]\w*)\[('[^']*'|\"[^\"]*\")\](\..+)?$")


@dataclass
class _PersonObjectSpec:
    """Represents one entry in the generated interview's ``objects:`` block."""

    name: str
    type: str = "ALPeopleList"
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class _ListCompletionSpec:
    """The DOCX attributes that make one item in a generated list complete."""

    name: str
    attributes: Tuple[str, ...]
    # DOCX fields with no AssemblyLine question, asked again for every item
    item_fields: Tuple[Any, ...] = ()


# Per-person default params that match AssemblyLine's ql_baseline.yml.
# Applied when no explicit quantity was specified (e.g., in "I'm feeling lucky" mode).
_PERSON_DEFAULT_PARAMS: Dict[str, Dict[str, Any]] = {
    "users": {"there_are_any": True},
    "children": {"ask_number": True},
    "witnesses": {"ask_number": True},
    "decedents": {"ask_number": True, "target_number": 1},
    "guardians_ad_litem": {"ask_number": True},
}

# Objects AssemblyLine defines and configures itself; the editor refuses to
# declare one for the same reason the generator leaves them alone.
_AL_MANAGED_OBJECTS: Set[str] = generator_constants.AL_MANAGED_OBJECTS


__all__ = [
    "attachment_download_html",
    "base_name",
    "create_package_zip",
    "DAField",
    "DAFieldGroup",
    "DAFieldList",
    "DAInterview",
    "DAQuestion",
    "DAQuestionList",
    "escape_double_quoted_yaml",
    "escape_quotes",
    "field_type_options",
    "fix_id",
    "generate_interview_from_path",
    "document_names",
    "DocumentName",
    "TemplateInput",
    "generate_interview_artifacts",
    "get_character_limit",
    "get_input_dimensions",
    "get_court_choices",
    "get_docx_validation_errors",
    "get_docx_variables",
    "get_docx_boolean_variables",
    "get_docx_function_type_hints",
    "get_fields",
    "get_help_document_text",
    "get_question_file_variables",
    "get_pdf_validation_errors",
    "get_pdf_variable_name_matches",
    "get_variable_name_warnings",
    "get_unhandled_field_type_warnings",
    "field_name_is_usable",
    "suggested_field_renames",
    "merged_field_names",
    "rename_field_screen_fields",
    "pdf_rename_mapping",
    "indent_by",
    "is_reserved_docx_label",
    "is_reserved_label",
    "is_url",
    "is_valid_python",
    "map_raw_to_final_display",
    "oneline",
    "ParsingException",
    "pdf_field_type_str",
    "reflect_fields",
    "remove_multiple_appearance_indicator",
    "to_yaml_file",
    "using_string",
    "varname",
    "split_option_field_name",
    "option_label",
    "unlikely_person_prefix",
    "person_prefix_needs_corroboration",
    "logic_to_code_block",
    "WeaverGenerationResult",
    "WeaverInterviewArtifacts",
]

always_defined = set(
    [
        "dict",
        "False",
        "i",
        "list",
        "menu_items",
        "multi_user",
        "nav",
        "None",
        "PY2",
        "role_event",
        "role_needed",
        "role",
        "speak_text",
        "string_types",
        "track_location",
        "True",
        "url_args",
        "x",
    ]
)
replace_square_brackets = re.compile(r"\\\[ *([^\\]+)\\\]")
end_spaces = re.compile(r" +$")
spaces = re.compile(r"[ \n]+")
invalid_var_characters = re.compile(r"[^A-Za-z0-9_]+")
digit_start = re.compile(r"^[0-9]+")
newlines = re.compile(r"\n")
remove_u = re.compile(r"^u")


class ParsingException(Exception):
    """Throws an error if we can't understand the labels somehow, so we can tell the user"""

    def __init__(
        self, message: str, description: Optional[str] = None, url: Optional[str] = None
    ):
        self.main_issue = message
        self.description = description
        self.url = url

        super().__init__(
            "main_issue: {}, description: {}, url: {}".format(message, description, url)
        )

    def __reduce__(self):
        return (ParsingException, (self.main_issue, self.description, self.url))


def get_court_choices() -> List[str]:
    return generator_constants.COURT_CHOICES


def attachment_download_html(url, label) -> str:
    return '<a href="' + url + '" download="">' + label + "</a>"


def get_character_limit(pdf_field_tuple, char_width=6, row_height=12) -> Optional[int]:
    """
    Take the pdf_field_tuple and estimate the number of characters that can fit
    in the field, based on the x/y bounding box.

    0: horizontal start
    1: vertical start
    2: horizontal end
    3: vertical end
    """
    dimensions = get_input_dimensions(pdf_field_tuple, char_width, row_height)
    if not dimensions:
        return None
    num_rows, num_cols = dimensions
    return num_rows * num_cols


def get_input_dimensions(
    pdf_field_tuple, char_width=6, row_height=12
) -> Optional[Tuple[int, int]]:
    """Estimate a PDF field's size in rows and characters per row.

    The character limit is just the product of the two, but the addendum needs
    the shape as well: `safe_value()` only preserves line breaks when it knows
    how wide a line is.

    Args:
        pdf_field_tuple: a field tuple as returned by `get_pdf_fields`.
        char_width (int): approximate pixels per character.
        row_height (int): approximate pixels per row.

    Returns:
        Optional[Tuple[int, int]]: (rows, characters per row), or None when the
        field has no usable bounding box.
    """
    # Make sure it's the right kind of tuple
    if (
        len(pdf_field_tuple) < 4
        or not pdf_field_tuple[3]
        or len(pdf_field_tuple[3]) < 4
    ):
        return None  # we can't really guess

    # Did a little testing for typical field width/number of chars with both w and e.
    # 176 = 25-34 chars. from w to e
    # 121 = 17-22
    # Average about 6 pixels width per character
    # about 12 pixels high is one row
    length = pdf_field_tuple[3][2] - pdf_field_tuple[3][0]
    height = pdf_field_tuple[3][3] - pdf_field_tuple[3][1]
    num_rows = int(height / row_height) if height > 12 else 1
    num_cols = int(length / char_width)
    if num_rows < 1 or num_cols < 1:
        return None
    return num_rows, num_cols


# A PDF field named `service_method+by_mail` says "this checkbox is the `by_mail`
# option of a question called `service_method`". `+` is deliberately not legal in
# a Python identifier, so it can never be confused with part of a variable name.
OPTION_SEPARATOR = "+"

# Field types that ask with a list of `choices`
# The most choices taken from a model's suggestion for one question
MAX_LLM_CHOICES = 20
CHOICE_FIELD_TYPES = [
    "multiple choice radio",
    "multiple choice checkboxes",
    "multiple choice dropdown",
    "multiple choice combobox",
    "multiselect",
]
# The ones whose answer is a dict of ticked options rather than a single value
MULTI_ANSWER_FIELD_TYPES = ["multiple choice checkboxes", "multiselect"]


def split_option_field_name(raw_field_name: str) -> Optional[Tuple[str, str]]:
    """Split a `parent+option` PDF field name into its two halves.

    Args:
        raw_field_name (str): a field name straight out of the PDF.

    Returns:
        Optional[Tuple[str, str]]: `(parent name, option value)`, or None if
        this isn't an option field. Both halves have to be usable: a name like
        `+mail` or `service_method+` is not a grouping, just an odd name.
    """
    if OPTION_SEPARATOR not in raw_field_name:
        return None
    parent, _, option = raw_field_name.partition(OPTION_SEPARATOR)
    # Only the first `+` separates; anything after it is part of the option
    parent_name = remove_multiple_appearance_indicator(varname(parent))
    option_value = varname(remove_multiple_appearance_indicator(option))
    if not parent_name or not option_value:
        return None
    return parent_name, option_value


def option_label(option_value: str) -> str:
    """A human-readable label for a `parent+option` choice."""
    return option_value.replace("_", " ").capitalize()


# Deciding that `X_name` means there is a person called `X` is a guess, and a
# wrong guess is expensive: the generated interview declares `X: ALPeopleList`
# and then gathers a whole list of people to fill in one text field. These rules
# were tuned against the field names of ~200 real court forms.

# If the last word of a candidate is one of these, the candidate names a thing,
# a moment or an attribute rather than a person. `case_name` is the name of a
# case; `hearing_by_phone` is how a hearing happens; `other_action_court_name`
# is a court.
NON_PERSON_FINAL_WORDS = frozenset(
    {
        # things a legal form talks about
        "account",
        "accounts",
        "action",
        "actions",
        "address",
        "amount",
        "amounts",
        "appeal",
        "appeals",
        "asset",
        "assets",
        "benefit",
        "benefits",
        "case",
        "cases",
        "claim",
        "claims",
        "count",
        "county",
        "court",
        "courts",
        "date",
        "dates",
        "debt",
        "debts",
        "description",
        "document",
        "documents",
        "email",
        "expense",
        "expenses",
        "fee",
        "fees",
        "form",
        "forms",
        "hearing",
        "hearings",
        "income",
        "judgment",
        "judgments",
        "mail",
        "method",
        "motion",
        "motions",
        "notice",
        "notices",
        "number",
        "order",
        "orders",
        "payment",
        "payments",
        "phone",
        "properties",
        "property",
        "reason",
        "reasons",
        "status",
        "time",
        "total",
        "trial",
        "type",
        "types",
        "value",
        # a name that ends here is describing a name, not a person
        "maiden",
        "name",
        "names",
        "signature",
        # function words: the candidate got cut off mid-phrase
        "a",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "with",
        # determiners and adjectives, i.e. `new_name`, `debts_pay_in_own`
        "all",
        "any",
        "both",
        "current",
        "each",
        "first",
        "former",
        "last",
        "new",
        "next",
        "old",
        "own",
        "previous",
        "same",
    }
)

# A candidate that starts like a question is a yes/no answer, not a person
NON_PERSON_LEADING_WORDS = frozenset(
    {
        "are",
        "can",
        "did",
        "do",
        "does",
        "had",
        "has",
        "have",
        "is",
        "may",
        "must",
        "needs",
        "receiving",
        "should",
        "wants",
        "was",
        "were",
        "will",
        "would",
    }
)

MINIMUM_PERSON_PREFIX_LENGTH = 3


def _person_prefix_words(prefix: str) -> List[str]:
    return [word for word in prefix.split("_") if word]


@lru_cache(maxsize=None)
def _indexed_person_prefix_pattern(reserved_prefixes: Tuple[str, ...]):
    return re.compile(
        r"^(?:" + "|".join(sorted(map(re.escape, reserved_prefixes))) + r")\d+_"
    )


def unlikely_person_prefix(
    prefix: str,
    reserved_prefixes=generator_constants.RESERVED_PREFIXES,
) -> Optional[str]:
    """Say why `prefix` almost certainly does not name a person, or None.

    Args:
        prefix (str): the part of a field name before a person-ish suffix, i.e.
            `inspector` from `inspector_name`.
        reserved_prefixes: the AssemblyLine prefixes that already mean something.

    Returns:
        Optional[str]: a short reason the guess should be rejected, or None if
        the prefix could plausibly name a person.
    """
    if len(prefix) < MINIMUM_PERSON_PREFIX_LENGTH:
        return "too short to be a meaningful name"
    # Must read as a snake_case variable, with no leading or trailing underscore
    if not re.match(r"^[a-z][a-z0-9_]*[a-z0-9]$", prefix):
        return "not a lowercase variable name"
    words = _person_prefix_words(prefix)
    if not words:
        return "no words in the name"
    if words[-1] in NON_PERSON_FINAL_WORDS:
        return f"ends in `{words[-1]}`, which describes a thing rather than a person"
    if words[0] in NON_PERSON_LEADING_WORDS:
        return f"starts with `{words[0]}`, so it reads as a yes/no question"
    # `users1_cell` from `users1_cell_phone`: an indexed AssemblyLine person
    # already, so the rest of the name is one of their attributes
    indexed_prefix = _indexed_person_prefix_pattern(tuple(reserved_prefixes))
    if indexed_prefix.match(prefix):
        return "is an attribute of an AssemblyLine person that already exists"
    return None


def person_prefix_needs_corroboration(
    prefix: str,
    reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
) -> bool:
    """True if one lone person-ish suffix isn't enough to trust this prefix.

    A prefix that starts with an AssemblyLine person word -- `user_affidavit`,
    `spouse_employer_name_address`, `plaintiff_previous` -- is far more likely
    to be an attribute of that person than a new list of people. Two or more
    different person-ish suffixes (a name *and* a phone number, say) are enough
    to overrule that.
    """
    words = _person_prefix_words(prefix)
    if len(words) < 2:
        return False
    for length in range(len(words) - 1, 0, -1):
        leading = "_".join(words[:length])
        if leading in reserved_pluralizers_map:
            return True
    return False


def varname(var_name: str) -> str:
    if var_name:
        var_name = var_name.strip()
        var_name = spaces.sub(r"_", var_name)
        var_name = invalid_var_characters.sub(r"", var_name)
        var_name = digit_start.sub(r"", var_name)
        # A label like "from" or "class" is a valid PDF field name but not a
        # usable Python identifier, so trailing-underscore it
        if keyword.iskeyword(var_name):
            var_name = var_name + "_"
        return var_name
    return var_name


def logic_to_code_block(items: List[Union[Dict, str]], indent_level=0) -> str:
    """Converts a list of logic items to a code block with the given indentation level

    Args:
        items (list): A list of logic items, of the form ['var0', {'condition': '...', 'children': ['var1']}, 'var2', 'var3', ...]
        indent_level (int, optional): The indentation level to use. Defaults to 0. Used for recursion.

    Returns:
        str: The code block, as a string
    """
    code_lines = []
    indent = "  " * indent_level  # Define the indentation (e.g., 2 spaces per level)
    for item in items:
        if isinstance(item, str):  # If the item is a string, it's a variable
            code_lines.append(f"{indent}{item}")
        elif isinstance(item, dict):  # If the item is a dictionary, it's a condition
            # Add the condition line with the current indentation
            condition_line = item["condition"]
            if not condition_line.startswith("if "):
                condition_line = (
                    "if " + condition_line
                )  # Add 'if' if it's not already there
            if not condition_line.endswith(":"):
                condition_line += ":"
            code_lines.append(f"{indent}{condition_line}")

            # Recursively process the children with increased indentation
            children_code = logic_to_code_block(item["children"], indent_level + 1)
            code_lines.append(children_code)

    return "\n".join(code_lines)


def _load_llms_module():
    """Load ALToolbox llms lazily so Weaver still works without it."""
    try:
        from docassemble.ALToolbox import llms

        return llms
    except Exception as exc:
        log(f"Unable to load docassemble.ALToolbox.llms: {exc!r}")
        return None


def _safe_short_label(label: str, max_length: int = 45) -> str:
    cleaned = re.sub(r"\s+", " ", str(label or "")).strip(" .:-")
    if not cleaned:
        return ""
    return cleaned[:max_length].strip()


def _load_prompts_config() -> Dict[str, Any]:
    global _PROMPTS_CACHE
    if _PROMPTS_CACHE is not None:
        return _PROMPTS_CACHE
    path, _ = path_and_mimetype("data/sources/prompts.yml")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
            if isinstance(loaded, dict):
                _PROMPTS_CACHE = loaded
            else:
                _PROMPTS_CACHE = {}
    except Exception as exc:
        log(f"Unable to load Weaver prompts from {path}: {exc!r}")
        _PROMPTS_CACHE = {}
    return _PROMPTS_CACHE


def _prompt_str(key: str, default: str) -> str:
    value = _load_prompts_config().get(key, default)
    return value if isinstance(value, str) else default


def _prompt_dict(key: str, default: Dict[str, str]) -> Dict[str, str]:
    value = _load_prompts_config().get(key, default)
    return value if isinstance(value, dict) else default


# Help pages are fetched with urllib's own user agent, gently: one request at
# a time to a site, at least a second apart, and a site that answers "too many
# requests" gets the wait it asks for, once, rather than another request now
_SECONDS_BETWEEN_REQUESTS = 1.0
_LONGEST_RETRY_WAIT = 10.0
_DEFAULT_RETRY_WAIT = 2.0
_next_request_at: Dict[str, float] = {}
_next_request_lock = threading.Lock()


def _wait_for_turn(host: str) -> None:
    """Space requests to one site at least `_SECONDS_BETWEEN_REQUESTS` apart."""
    with _next_request_lock:
        now = time.monotonic()
        start = max(now, _next_request_at.get(host, now))
        _next_request_at[host] = start + _SECONDS_BETWEEN_REQUESTS
    if start > now:
        time.sleep(start - now)


def _retry_wait(retry_after: Optional[str]) -> Optional[float]:
    """Seconds a `Retry-After` header asks for, or None if it is too long.

    Args:
        retry_after (Optional[str]): seconds, or an HTTP date, or None.

    Returns:
        Optional[float]: how long to wait before the one retry, or None to
        give up.
    """
    wait = _DEFAULT_RETRY_WAIT
    if retry_after:
        try:
            wait = float(retry_after)
        except ValueError:
            try:
                wait = parsedate_to_datetime(retry_after).timestamp() - time.time()
            except (TypeError, ValueError):
                wait = _DEFAULT_RETRY_WAIT
    return max(wait, 0.0) if wait <= _LONGEST_RETRY_WAIT else None


def _extract_help_page_text(url: str, max_chars: int = 12000) -> str:
    if not url or not is_url(url):
        return ""

    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return ""
    host = parsed.hostname
    if not host:
        return ""

    def _is_private_or_local(hostname: str) -> bool:
        try:
            ip_obj = ipaddress.ip_address(hostname)
            return (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            )
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(hostname, None)
        except Exception:
            return True
        for info in infos:
            address = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(address)
            except ValueError:
                return True
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_multicast
                or ip_obj.is_reserved
                or ip_obj.is_unspecified
            ):
                return True
        return False

    if _is_private_or_local(host):
        log(f"Blocked unsafe help_page_url host={host!r}")
        return ""

    html_text = ""
    for attempt in range(2):
        _wait_for_turn(host)
        try:
            # URL safety is validated above before fetching.
            with urlopen(url, timeout=10) as response:  # nosec B310
                content_type = str(
                    response.headers.get("Content-Type", "") or ""
                ).lower()
                if content_type and (
                    "text/html" not in content_type
                    and "application/xhtml+xml" not in content_type
                ):
                    log(
                        f"Skipped help_page_url={url!r} because content-type is {content_type!r}"
                    )
                    return ""
                max_bytes = 2_000_000
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raw = raw[:max_bytes]
                html_text = raw.decode("utf-8", errors="replace")
            break
        except HTTPError as exc:
            wait = (
                _retry_wait(exc.headers.get("Retry-After") if exc.headers else None)
                if exc.code in (429, 503) and attempt == 0
                else None
            )
            if wait is None:
                log(f"Unable to fetch help_page_url={url!r}: {exc!r}")
                return ""
            log(f"help_page_url={url!r} asked us to slow down; retrying in {wait:.0f}s")
            time.sleep(wait)
        except Exception as exc:
            log(f"Unable to fetch help_page_url={url!r}: {exc!r}")
            return ""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html_text, "html.parser")
        for tag in soup(
            ["script", "style", "noscript", "svg", "canvas", "nav", "footer"]
        ):
            tag.decompose()
        text = soup.get_text("\n")
        cleaned = re.sub(r"\n{3,}", "\n\n", text)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
        return cleaned[:max_chars]
    except ImportError:
        log("Unable to parse help page HTML: beautifulsoup4 is not installed")
        return ""
    except Exception as exc:
        log(f"Unable to parse help page HTML for {url!r}: {exc!r}")
        return ""


# The metadata a model drafts that the person using the interview reads, and
# so gets the plain-language check; URLs and one-word document kinds don't
def _needs_room_to_answer(field_obj: Any, label: str) -> bool:
    """True if a field the model typed as one line of text needs a text area.

    A DOCX field whose name or label is narrative ("appeal_arguments", "Legal
    arguments") does. A PDF box's own size says how much fits, so a PDF field
    only keeps an area the box already called for.
    """
    already_area = (
        getattr(field_obj, "field_type", "") == "area"
        or getattr(field_obj, "field_type_guess", "") == "area"
    )
    if getattr(field_obj, "source_document_type", "") == "pdf":
        return already_area
    return already_area or label_calls_for_area(label)


def _normalize_field_type(value: str) -> Optional[str]:
    if not value:
        return None
    normalized = str(value).strip().lower()
    aliases = {
        "radio": "multiple choice radio",
        "checkbox": "yesno",
        "checkboxes": "multiple choice checkboxes",
        "dropdown": "multiple choice dropdown",
        "combobox": "multiple choice combobox",
        "multichoice": "multiple choice radio",
        "multiple_choice_radio": "multiple choice radio",
        "multiple_choice_checkboxes": "multiple choice checkboxes",
        "multiple_choice_dropdown": "multiple choice dropdown",
        "multiple_choice_combobox": "multiple choice combobox",
    }
    candidate = aliases.get(normalized, normalized)
    allowed = {
        option_key
        for option in field_type_options()
        for option_key in option.keys()
        if option_key not in {"skip this field", "code"}
    }
    return candidate if candidate in allowed else None


def _llm_choice_lines(raw_choices: Any) -> List[str]:
    """Turn the choices a model suggested into `choices:` lines.

    Each line is `"Label": value`. Quoting the label keeps a choice like
    `Other: explain` from breaking the YAML, and the value is an identifier so
    it is safe to compare against in an attachment.

    Args:
        raw_choices (Any): a list of labels, or of `{"label", "value"}` dicts.

    Returns:
        List[str]: one line per usable choice, without duplicates.
    """
    if not isinstance(raw_choices, list):
        return []
    lines: List[str] = []
    seen: Set[str] = set()
    for raw in raw_choices[:MAX_LLM_CHOICES]:
        if isinstance(raw, dict):
            label = str(raw.get("label") or raw.get("value") or "")
            value = str(raw.get("value") or label)
        else:
            label = value = str(raw)
        label = _safe_short_label(label, 80)
        value = varname(value).lower()
        if not label or not value or value in seen:
            continue
        seen.add(value)
        lines.append(f"{json.dumps(label)}: {value}")
    return lines


def _classification_key(response: Any, choices: Mapping[str, str]) -> str:
    """The choice key a `classify_text` reply names, or the reply unchanged.

    The model is shown the choices as a dict, and often answers by echoing one
    entry of it -- `"{'appeal': 'Part of an appeal'}"` instead of `appeal`.
    Taking that at face value silently threw the classification away.

    Args:
        response (Any): what `classify_text` returned.
        choices (Mapping[str, str]): the choices it was asked to pick from.

    Returns:
        str: the one choice key the reply names, else the stripped reply.
    """
    text = str(response or "").strip()
    by_folded_key = {str(key).casefold(): str(key) for key in choices}
    if text.casefold() in by_folded_key:
        return by_folded_key[text.casefold()]
    try:
        parsed = ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        parsed = None
    if isinstance(parsed, dict) and len(parsed) == 1:
        key = str(next(iter(parsed))).casefold()
        if key in by_folded_key:
            return by_folded_key[key]
    # Otherwise, accept a reply that quotes exactly one of the keys
    named = {
        key
        for folded, key in by_folded_key.items()
        if re.search(r"""['"]""" + re.escape(folded) + r"""['"]""", text.casefold())
    }
    if len(named) == 1:
        return named.pop()
    return text


def _classify(
    llms: Any, text: str, choices: Mapping[str, str], default_response: str, model: str
) -> str:
    """Ask `llms.classify_text`, and read the reply as one of the choice keys."""
    return _classification_key(
        llms.classify_text(
            text=text, choices=choices, default_response=default_response, model=model
        ),
        choices,
    )


def _current_field_type(field: "DAField") -> str:
    """The type a field is asked with: the author's choice, else the guess."""
    if hasattr(field, "field_type"):
        return str(field.field_type)
    return str(getattr(field, "field_type_guess", "text"))


def _show_if_condition(
    variable: str, field_type: str, choice: Optional[str] = None
) -> Tuple[Any, str]:
    """The `show if` for asking only after `variable` (is `choice`), and the
    same condition as an attachment expression."""
    if choice is None:
        return variable, variable
    if field_type == "multiple choice radio":
        return {"variable": variable, "is": choice}, f"{variable} == {choice!r}"
    condition = f"{variable}[{choice!r}]"
    return condition, condition


def _grouped_field_definition(field: "DAField") -> "FieldDefinition":
    """The definition a regrouped screen uses to recreate `field`."""
    definition: Dict[str, Any] = {
        "field": field.variable,
        "label": field.label if hasattr(field, "label") else field.variable_name_guess,
        "datatype": _current_field_type(field),
    }
    if getattr(field, "choices", ""):
        definition["choices"] = str(field.choices).splitlines()
    if getattr(field, "show_if", None):
        definition["show if"] = field.show_if
    return cast("FieldDefinition", definition)


def _field_updates_from_llm_response(
    response: Dict[str, Any], custom_fields: List["DAField"]
) -> Dict[str, Dict[str, Any]]:
    updates: Dict[str, Dict[str, Any]] = {}
    by_variable = {field.variable: field for field in custom_fields}
    for variable, llm_value in response.items():
        if variable not in by_variable:
            continue
        choice_lines: List[str] = []
        if isinstance(llm_value, dict):
            new_label = llm_value.get("label", "")
            new_datatype = llm_value.get("datatype", "")
            choice_lines = _llm_choice_lines(llm_value.get("choices"))
        else:
            new_label = llm_value
            new_datatype = ""
        cleaned = _safe_short_label(str(new_label), 45)
        normalized_datatype = _normalize_field_type(str(new_datatype))
        if not cleaned and not normalized_datatype:
            continue
        updates[variable] = {}
        if cleaned:
            updates[variable]["label"] = cleaned
        if normalized_datatype:
            updates[variable]["datatype"] = normalized_datatype
            if normalized_datatype in CHOICE_FIELD_TYPES and choice_lines:
                updates[variable]["choices"] = choice_lines
    return updates


# Next-steps passages a model drafts, as keys of `custom_next_steps_instructions`
_NEXT_STEPS_PASSAGES = (
    "what_happens_next",
    "what_can_decision_maker_do",
    "what_happens_if_i_win",
)
# Where a metadata draft waits for the author when it isn't applied right away
_DRAFT_METADATA_ATTRIBUTES = {
    "intro_prompt": "llm_draft_intro_prompt",
    "description": "llm_draft_description",
    "can_I_use_this_form": "llm_draft_can_i_use_this_form",
    "getting_started": "llm_draft_getting_started",
    "when_you_are_finished": "llm_draft_when_you_are_finished",
    **{name: f"llm_draft_next_steps_{name}" for name in _NEXT_STEPS_PASSAGES},
}


class DAFieldGroup(Enum):
    RESERVED = "reserved"
    BUILT_IN = "built in"
    SIGNATURE = "signature"
    CUSTOM = "custom"


def field_type_options() -> List[Dict[str, str]]:
    return [
        {"text": "Text"},
        {"area": "Area"},
        {"yesno": "Yes/no checkbox"},
        {"noyes": "No/yes checkbox"},
        {"yesnoradio": "Yes/no radio"},
        {"noyesradio": "No/yes radio"},
        {"integer": "Whole number"},
        {"number": "Number"},
        {"currency": "Currency"},
        {"date": "Date"},
        {"email": "Email"},
        {"multiple choice dropdown": "Drop-down"},
        {"multiple choice combobox": "Combobox"},
        {"multiple choice radio": "Radio buttons"},
        {"multiple choice checkboxes": "Checkboxes"},
        {"multiselect": "Multi-select"},
        {"file": "Uploaded file"},
        {"code": "Python code"},
        {"skip this field": "[Skip this field]"},
    ]


class DAField(DAObject):
    """A field represents a Docassemble field/variable. I.e., a single piece of input we are gathering from the user.
    Has several important attributes that need to be set:
    * `raw_field_names`: list of field names directly from the PDF or the template text directly from the DOCX.
      In the case of PDFs, there could be multiple, i.e. `child__0` and `child__1`
    * `variable`: the field name that has been turned into a valid identifier, spaces to `_` and stripped of
      non identifier characters
    * `final_display_var`: the docassemble python code that computes exactly what the author wants in their PDF

    In many of the methods, you'll also find two other common versions of the field, computed on the fly:
    * `trigger_gather`: returns the statement that causes docassemble to correctly ask the question for this variable,
       e.g. `users.gather()` to get the `user.name.first`
    * `settable_var`: the settable / assignable data backing `final_display_var`, e.g. `address.address` for `address.block()`
    * `full_visual`: shows the full version of the backing data in a readable way, i.e. `address.block()` for `address.zip`
      TODO(brycew): not fully implemented yet
    """

    def init(self, **kwargs):
        self.source_template_types = []
        return super().init(**kwargs)

    @property
    def complete(self) -> bool:
        self.variable
        self.label
        if not hasattr(self, "group"):
            self.group = DAFieldGroup.CUSTOM
        return True

    def fill_in_docx_attributes(
        self,
        new_field_name: str,
        reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
        used_as_condition: bool = False,
        type_hint: Optional[str] = None,
        choice_hint: Optional[Tuple[str, List[str]]] = None,
    ):
        """The DAField class expects a few attributes to be filled in.
        We have a lot less info than for PDF fields, so the name carries most
        of the guess. Two pieces of context can be read off the template
        itself: `type_hint`, when the author wrapped the variable in a display
        function that only accepts one datatype, and `used_as_condition`, when
        the template only ever tests the variable for truthiness.
        """
        self.raw_field_names: List[str] = [new_field_name]
        # For docx, we can't change the field name from the document itself, has to be the same
        self.variable: str = new_field_name
        self.final_display_var: str = new_field_name
        self.has_label: bool = True

        # variable_name_guess is the placeholder label for the field
        variable_name_guess = self.variable.replace("_", " ").capitalize()
        keyed = STRING_KEYED_VARIABLE.match(self.variable)
        if keyed and not keyed.group(3):
            # `inspector_information['Zip']`: the key is what the author called it
            variable_name_guess = keyed.group(2)[1:-1]
        self.variable_name_guess = variable_name_guess

        if self.variable.endswith(".signature"):
            self.field_type_guess = "signature"
        elif choice_hint:
            # The template's own `if` tests say what the answers can be
            kind, values = choice_hint
            self.field_type_guess = {
                "checkboxes": "multiple choice checkboxes",
            }.get(kind, "multiple choice radio")
            self.choices = "\n".join(docx_choice_lines(kind, values))
            self.choices_from_template = True
            if kind == "yesno_value":
                self.variable_name_guess = (
                    f"{variable_name_guess.rstrip('?')}: {_choice_label(values[0])}?"
                )
        elif type_hint:
            # The author wrapped this in something like `output_checkbox()`,
            # which is a stronger signal than anything the name can give us
            self.field_type_guess = type_hint
            if type_hint == "date" and self.variable.endswith("_date"):
                self.variable_name_guess = f"Date of {variable_name_guess[:-5]}"
        elif self.variable.endswith("_date"):
            self.field_type_guess = "date"
            self.variable_name_guess = f"Date of {variable_name_guess[:-5]}"
        elif self.variable.endswith("_amount"):
            self.field_type_guess = "currency"
        elif self.variable.endswith("_value"):
            self.field_type_guess = "currency"
        elif used_as_condition:
            # The template only ever asks "is this set?", so it's a yes/no
            self.field_type_guess = "yesno"
        else:
            self.field_type_guess = datatype_from_name(self.variable, "docx") or "text"

    def fill_in_pdf_attributes(
        self,
        pdf_field_tuple: Any,
        custom_plurals: Dict[str, str],
        one_based_names: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Let's guess the type of each field from the name / info from PDF

        `one_based_names` respells zero-based people fields for this template;
        see :func:`one_based_field_names`.
        """
        if not custom_plurals:
            custom_plurals = {}
        # The raw name of the field from the PDF: must go in attachment block
        self.raw_field_names = [pdf_field_tuple[0]]
        # `parent+option` says this field is one choice of a bigger question, so
        # the variable is the parent and the part after the `+` is the answer
        parent_and_option = split_option_field_name(self.raw_field_names[0])
        name_for_variable = (
            parent_and_option[0] if parent_and_option else self.raw_field_names[0]
        )
        if one_based_names:
            name_for_variable = one_based_names.get(
                name_for_variable, name_for_variable
            )
        # turns field_name into a valid python identifier: must be one per field
        self.variable = remove_multiple_appearance_indicator(varname(name_for_variable))
        # the variable, in python: i.e., users[1].name.first
        self.final_display_var = map_raw_to_final_display(
            self.variable, custom_people_plurals_map=custom_plurals
        )

        variable_name_guess = self.variable.replace("_", " ").capitalize()
        self.has_label = True
        if len(pdf_field_tuple) >= 4 and pdf_field_tuple[2] and pdf_field_tuple[3]:
            # Where the box sits, to read what the PDF prints around it
            self.pdf_location = (
                int(pdf_field_tuple[2]),
                [float(value) for value in pdf_field_tuple[3]],
            )
        dimensions = get_input_dimensions(pdf_field_tuple)
        if dimensions:
            self.input_rows, self.input_width = dimensions
            self.maxlength: Optional[int] = self.input_rows * self.input_width
        else:
            self.maxlength = None
        self.variable_name_guess = variable_name_guess

        self.export_value = pdf_field_tuple[5] if len(pdf_field_tuple) >= 6 else ""
        if parent_and_option:
            option_value = parent_and_option[1]
            self.option_value = option_value
            self.option_values = {self.raw_field_names[0]: option_value}
            self.field_type_guess = "multiple choice radio"
            self.choice_options = [option_value]
            return
        if self.variable.endswith("_date"):
            self.field_type_guess = "date"
            self.variable_name_guess = "Date of " + self.variable[:-5].replace("_", " ")
        elif self.variable.endswith("_yes") or self.variable.endswith("_no"):
            self.field_type_guess = "yesno"
            name_no_suffix = (
                self.variable[:-3]
                if self.variable.endswith("_no")
                else self.variable[:-4]
            )
            self.variable_name_guess = name_no_suffix.replace("_", " ").capitalize()
        elif pdf_field_tuple[4] == "/Btn":
            if str(self.export_value.lower()) in [
                "yes",
                "true",
                "on",
                "no",
                "false",
                "off",
                "",
            ]:
                self.field_type_guess = "yesno"
            else:
                self.field_type_guess = "multiple choice radio"
                self.choice_options = [self.export_value]
        elif pdf_field_tuple[4] == "/Sig":
            self.field_type_guess = "signature"
        elif self.maxlength and self.maxlength > 100:
            self.field_type_guess = "area"
        elif self.variable.endswith("_amount"):
            self.field_type_guess = "currency"
        elif self.variable.endswith("_value"):
            self.field_type_guess = "currency"
        else:
            self.field_type_guess = (
                datatype_from_name(
                    self.variable, "pdf", knows_box_size=bool(dimensions)
                )
                or "text"
            )

        # `/Ch` is a drop-down or list box. Docassemble can't fill one reliably,
        # so it needs to be called out rather than silently treated as text.
        self.pdf_field_type = str(pdf_field_tuple[4])
        if self.pdf_field_type not in ["/Sig", "/Btn", "/Tx"]:
            self.field_type_not_handled = True

    def mark_type_not_handled(self) -> None:
        """Flag a field whose PDF type Docassemble can't fill.

        Some PDFs declare a field's type on a parent field rather than on the
        widget, so the field arrives here looking like plain text. Reading the
        real type back out of the PDF catches those.
        """
        self.field_type_not_handled = True

    def unhandled_type_reason(self) -> Optional[str]:
        """A short explanation of why this field's PDF type won't work, if it won't."""
        if not getattr(self, "field_type_not_handled", False):
            return None
        if getattr(self, "pdf_field_type", "") == "/Ch":
            return (
                f"`{ self.variable }` is a drop-down or list box. Docassemble cannot "
                "fill those reliably, so it will be treated as a plain text field. "
                "Change it to a text field, a checkbox, or a group of radio buttons."
            )
        return (
            f"`{ self.variable }` uses a PDF field type "
            f"(`{ getattr(self, 'pdf_field_type', 'unknown') }`) that the interview "
            "generator does not handle. Change it to a text field, a checkbox, or a "
            "digital signature field."
        )

    def is_option_group(self) -> bool:
        """True if several `parent+option` PDF fields collapsed into this one."""
        return bool(getattr(self, "option_values", None))

    def choices_string(self) -> str:
        """The newline-separated `Label: value` list a choice field asks with."""
        return "\n".join(
            f"{option_label(option)}: {option}"
            for option in getattr(self, "choice_options", [])
        )

    def money_expression(self) -> str:
        """How a money field prints; without a "$" when the PDF prints its own."""
        if getattr(self, "pdf_prints_dollar_sign", False):
            return f"thousands({self.final_display_var}, show_decimals=True)"
        return f"currency({self.final_display_var})"

    def ensure_choices(self) -> None:
        """Give a choice question something to choose, or ask it as text.

        Any step that sets a field's type (the rules, the AI, an author's
        screen definitions) can pick a choice type without choices. Writing
        that out would make a question that can't be answered.
        """
        field_type = getattr(self, "field_type", None)
        if field_type not in CHOICE_FIELD_TYPES or getattr(self, "choices", None):
            return
        self.choices = self.choices_string()
        if not self.choices:
            log(
                f"Field {self.variable!r} is {field_type!r} but has no "
                "choices; asking for it as text instead",
                "warning",
            )
            self.field_type = "text"

    def option_fill_expression(self, raw_field_name: str) -> str:
        """What to write into one PDF field of a `parent+option` group.

        A single-answer question (radio, dropdown, combobox) stores the chosen
        option, so each box is ticked by comparing against it. A multi-answer
        question (checkboxes, multiselect) stores a dict, so each box reads its
        own key.

        Args:
            raw_field_name (str): the PDF field name to fill.

        Returns:
            str: a Python expression for the attachment block.
        """
        option = self.option_values[raw_field_name]
        field_type = getattr(self, "field_type", None) or self.field_type_guess
        if field_type in MULTI_ANSWER_FIELD_TYPES:
            return f"{self.final_display_var}[{option!r}]"
        return f"{self.final_display_var} == {option!r}"

    def mark_as_paired_yesno(self, paired_field_names: List[str]):
        """Marks this field as actually representing multiple template fields:
        some with `variable_name`_yes and some with `variable_name`_no
        """
        self.paired_yesno = True
        if self.variable.endswith("_no"):
            self.raw_field_names = paired_field_names + self.raw_field_names
            self.variable = self.variable[:-3]
            self.final_display_var = self.final_display_var[:-3]
        elif self.variable.endswith("_yes"):
            self.raw_field_names = self.raw_field_names + paired_field_names
            self.variable = self.variable[:-4]
            self.final_display_var = self.final_display_var[:-4]

    def mark_with_duplicate(self, duplicate_field_names: List[str]):
        """Marks this field as actually representing multiple template fields, and
        hanging on to the original names of all of the duplicates
        """
        self.raw_field_names += duplicate_field_names

    def get_single_field_screen(self) -> str:
        settable_version = self.get_settable_var()
        if self.field_type == "yesno":
            return "yesno: {}".format(settable_version)
        elif self.field_type == "yesnomaybe":
            return "yesnomaybe: {}".format(settable_version)
        else:
            return ""

    def need_maxlength(self) -> bool:
        if hasattr(self, "field_type") and self.field_type not in [
            "email",
            "area",
            "text",
        ]:
            return False
        return (
            hasattr(self, "maxlength")
            and bool(self.maxlength)
            and not (hasattr(self, "send_to_addendum") and self.send_to_addendum)
        )

    def safe_value_kwargs(self) -> str:
        """Extra arguments for the generated `safe_value()` call, as YAML text.

        `safe_value()` measures a multi-line answer in lines rather than
        characters, and it works out how many lines fit by dividing the
        overflow trigger by the input width. Left at its default of 80, a field
        that is 25 characters wide over 3 rows looks like it holds no complete
        lines at all, so passing the width we measured off the PDF is what makes
        the split land in the right place.
        """
        input_width = getattr(self, "input_width", None)
        if not input_width:
            return ""
        return f", input_width={input_width}"

    def _maxlength_str(self) -> str:
        if (
            hasattr(self, "maxlength")
            and self.maxlength
            and not (hasattr(self, "send_to_addendum") and self.send_to_addendum)
        ):
            return "    maxlength: {}".format(self.maxlength)
        else:
            return ""

    def user_ask_about_field(self):
        field_questions = []
        settable_var = self.get_settable_var()
        if hasattr(self, "paired_yesno") and self.paired_yesno:
            field_title = (
                f"{ self.final_display_var } (will be expanded to include _yes and _no)"
            )
        elif len(self.raw_field_names) > 1:
            field_title = f"{ settable_var } (will be expanded to all instances)"
        elif self.raw_field_names[0] != settable_var:
            field_title = (
                f"{ settable_var } (will be renamed to { self.raw_field_names[0] })"
            )
        else:
            field_title = self.final_display_var

        field_questions.append({"note": f"""
                                <h2 class="h5 prompt-heading">{self.final_display_var}</h2>
                                """})
        field_questions.append(
            {
                "label": f"Prompt",
                # "label above field": True,
                "field": self.attr_name("label"),
                "default": self.variable_name_guess,
                "label above field": True,
                "grid": 6,
                "js hide if": f"val('{ self.attr_name('field_type') }') === 'skip this field' || val('{ self.attr_name('field_type') }') === 'code'",
            }
        )
        field_questions.append(
            {
                "label": "Type",
                # "label above field": True,
                "field": self.attr_name("field_type"),
                "label above field": True,
                "grid": 3,
                "code": "field_type_options()",
                "default": (
                    self.field_type_guess if hasattr(self, "field_type_guess") else None
                ),
            }
        )
        field_questions.append(
            {
                "label": "Optional",
                "field": self.attr_name("is_optional"),
                "datatype": "yesnowide",
                "label above field": True,
                "grid": 3,
                "help": "Check the box if this field is not required",
                "js hide if": f"val('{ self.attr_name('field_type') }') === 'skip this field' || val('{ self.attr_name('field_type') }') === 'code'",
            }
        )
        field_questions.append(
            {
                "label": f"Complete the expression, `{self.final_display_var} = `",
                "field": self.attr_name("code"),
                "show if": {"variable": self.attr_name("field_type"), "is": "code"},
                "help": f"Enter a valid Python expression, such as `'Hello World'` or `users[0].birthdate.plus(days=10)`. This will create a code block like `{self.final_display_var} = expression`",
            }
        )
        field_questions.append(
            {
                "label": "Options (one per line)",
                "field": self.attr_name("choices"),
                "datatype": "area",
                "js show if": f"['multiple choice dropdown','multiple choice combobox','multiselect', 'multiple choice radio', 'multiple choice checkboxes'].includes(val('{ self.attr_name('field_type') }'))",
                "default": (
                    "\n".join(
                        [
                            f"{opt.capitalize().replace('_', ' ')}: {opt}"
                            for opt in self.choice_options
                        ]
                    )
                    if hasattr(self, "choice_options")
                    else None
                ),
                "help": "Like `Descriptive name: key_name`, or just `Descriptive name`",
                "hint": "Descriptive name: key_name",
            }
        )
        if hasattr(self, "maxlength"):
            field_questions.append(
                {
                    "label": "Send overflow text to addendum",
                    "field": self.attr_name("send_to_addendum"),
                    "datatype": "yesno",
                    "js show if": f"val('{ self.attr_name('field_type') }') === 'area' ",
                    "help": "Check the box to send text that doesn't fit in the PDF to an additional page, instead of limiting the input length.",
                }
            )
        return field_questions

    def trigger_gather(
        self,
        custom_plurals: Optional[Iterable[str]] = None,
        reserved_whole_words=generator_constants.RESERVED_WHOLE_WORDS,
        undefined_person_prefixes=generator_constants.UNDEFINED_PERSON_PREFIXES,
        reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    ):
        """Turn the docassemble variable string into an expression
        that makes DA ask a question for it. This is mostly
        calling `gather()` for lists

        Args:
          custom_plurals: a list of variables strs that users have marked as being lists of people
        """

        if getattr(self, "standalone_address", None):
            return self.standalone_address + ".address"
        if getattr(self, "singleton_person", None):
            return self.singleton_person + ".name.first"

        GATHER_CALL = ".gather()"
        # AssemblyLine asks whether there are exhibits, then for each upload
        if getattr(self, "exhibit_document", None):
            return self.exhibit_document + ".exhibits" + GATHER_CALL
        # A box in a numbered row is filled by gathering the whole list
        if getattr(self, "row_list", None):
            return self.row_list + GATHER_CALL
        # HACK LITCon 2023 TODO
        # preferred_name and previous_names won't work w/ current structure of generator_constants
        if self.final_display_var.endswith(".preferred_name"):
            return self.final_display_var + ".first"
        if self.final_display_var.endswith(".preferred_name.first"):
            return self.final_display_var
        if self.final_display_var.endswith("previous_names"):
            return self.final_display_var + GATHER_CALL
        if re.search(r"previous_names\[\d\]$", self.final_display_var):
            return self.final_display_var[: -len("[0]")] + GATHER_CALL
        # NOTE: this only works through previous_names[9]

        if not custom_plurals:
            custom_plurals = []
        if self.final_display_var in reserved_whole_words:
            return self.final_display_var

        if (
            self.final_display_var in reserved_pluralizers_map.values()
            or self.final_display_var in custom_plurals
        ):
            return self.final_display_var + GATHER_CALL

        # Deal with more complex matches to prefixes
        # Everything before the first period and everything from the first period to the end
        var_with_attribute = self.get_settable_var()
        var_parts = re.findall(r"([^.]+)(\.[^.]*)?", var_with_attribute)

        # test for existence (empty strings result in a tuple)
        if not var_parts:
            return self.final_display_var
        # The prefix, ensuring no key or index
        prefix = re.sub(r"\[.+\]", "", var_parts[0][0])
        has_plural_prefix = (
            prefix in reserved_pluralizers_map.values() or prefix in custom_plurals
        )
        has_singular_prefix = prefix in undefined_person_prefixes

        if has_plural_prefix or has_singular_prefix:
            first_attribute = var_parts[0][1]
            if has_plural_prefix and (
                # HACK LITCon 2023 - hardcode previous_names list
                first_attribute == ""
                or first_attribute == ".name"
                or first_attribute
                in [
                    ".previous_names[0]",
                    ".previous_names[1]",
                    ".previous_names[2]",
                    ".previous_names[3]",
                    ".previous_names[4]",
                ]
            ):
                return prefix + GATHER_CALL
            elif first_attribute in (
                ".address",
                ".mailing_address",
                ".service_address",
            ):
                return var_parts[0][0] + first_attribute + ".address"
            else:
                return var_parts[0][0] + first_attribute
        else:
            return self.final_display_var

    def get_settable_var(
        self,
        display_to_settable_suffix=generator_constants.DISPLAY_SUFFIX_TO_SETTABLE_SUFFIX,
    ):
        if getattr(self, "singleton_person", None):
            return self.singleton_person + ".name.first"
        if getattr(self, "standalone_address", None):
            if not self.final_display_var.endswith("()"):
                return self.final_display_var
            return self.standalone_address + ".address"
        return substitute_suffix(self.final_display_var, display_to_settable_suffix)

    def _get_attributes(
        self,
        full_display_map=generator_constants.FULL_DISPLAY,
        primitive_pluralizer=generator_constants.RESERVED_PRIMITIVE_PLURALIZERS_MAP,
    ):
        """Returns attributes of this DAField, notably without the leading "prefix", or object name
        * the plain attribute, not ParentCollection, but the direct attribute of the ParentCollection
        * the "full display", an expression that shows the whole attribute in human readable form
        * an expression that causes DA to set to this field

        For example: the DAField `user[0].address.zip` would return ('address', 'address.block()', 'address.address')
        """
        label_parts = re.findall(r"([^.]*)(\..*)*", self.get_settable_var())

        prefix_with_index = label_parts[0][0]
        prefix = re.sub(r"\[.+\]", "", prefix_with_index)
        settable_attribute = label_parts[0][1].lstrip(".")
        if prefix in primitive_pluralizer.keys():
            # It's just a primitive (either by itself or in a list). I.e. docket_numbers
            settable_attribute = ""
            plain_att = ""
            full_display_att = ""
        else:
            if settable_attribute == "" or settable_attribute == "name":
                settable_attribute = "name.first"
            if (
                settable_attribute == "address"
                or settable_attribute == "mailing_address"
                or settable_attribute == "service_address"
            ):
                settable_attribute += ".address"
            plain_att = re.findall(r"([^.]*)(\..*)*", settable_attribute)[0][0]
            full_display_att = substitute_suffix(
                "." + plain_att, full_display_map
            ).lstrip(".")
        return (plain_att, full_display_att, settable_attribute)

    @staticmethod
    def _get_parent_variable(
        var_with_attribute: str,
        custom_plurals: Iterable[str],
        undefined_person_prefixes=generator_constants.UNDEFINED_PERSON_PREFIXES,
        reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    ) -> Tuple[str, str]:
        """Gets the parent object or list that holds the data that is in var_with_attribute, as well
        as what type the object is
        For example, `users[0].name` and `users[1].name.last` will both return `users`.
        """
        if not custom_plurals:
            custom_plurals = []
        var_parts = re.findall(r"([^.]+)(\.[^.]*)?", var_with_attribute)
        if not var_parts:
            return var_with_attribute, "not var"

        # Either indexed, or no need to be indexed
        indexed_var = var_parts[0][0]

        # The prefix, ensuring no key or index
        prefix = re.sub(r"\[.+\]", "", indexed_var)

        has_plural_prefix = (
            prefix in reserved_pluralizers_map.values() or prefix in custom_plurals
        )
        if has_plural_prefix:
            return prefix, "list"

        has_singular_prefix = prefix in undefined_person_prefixes
        if has_singular_prefix:
            return prefix, "object"
        return var_with_attribute, "primitive"

    def __str__(self) -> str:
        return self.variable

    def __repr__(self) -> str:
        return f"{self.variable} ({self.raw_field_names}, {self.final_display_var})"


INDEXED_LIST_REFERENCE = re.compile(r"^([A-Za-z_]\w*)\[(\d+)\]")


def row_attachment_expression(field: "DAField", item_lists: Mapping[str, bool]) -> str:
    """What one box of a numbered row prints: its item's attribute, or blank.

    Money is formatted only when the row exists, since `currency()` of a
    missing item's blank value would fail if `skip undefined` is off.
    """
    expression = attachment_reference(field.final_display_var, item_lists)
    if not getattr(field, "row_money", False):
        return expression
    return (
        f"{field.money_expression()} "
        f'if {field.row_list}.number() > {field.row_index} else ""'
    )


def signature_fields_expression(
    triggers: Sequence[str], item_lists: Mapping[str, bool]
) -> str:
    """The `signature_fields` list, leaving out people the user didn't enter.

    A form with room for two guardians names `guardians[1].signature`, and
    AssemblyLine's signature flow looks up every name on the list, so one
    guardian meant an IndexError (found running a draft on a server). Slots
    that may be missing are added only when the list is long enough.
    """
    always: List[str] = []
    maybe: List[str] = []
    for trigger in triggers:
        match = INDEXED_LIST_REFERENCE.match(trigger)
        if match and match.group(1) in item_lists:
            index = int(match.group(2))
            if index > 0 or not item_lists[match.group(1)]:
                maybe.append(
                    f"([{trigger!r}] if {match.group(1)}.number() > {index} else [])"
                )
                continue
        always.append(trigger)
    return " + ".join([repr(always)] + maybe)


def lists_that_may_run_short(objects: Iterable[Any]) -> Dict[str, bool]:
    """The lists in an `objects:` block, and whether each always has a first item.

    `users` declared with `there_are_any=True`, or any list with a
    `target_number`, can't be empty, so its `[0]` is always there.

    Args:
        objects (Iterable[Any]): the generated interview's object entries.

    Returns:
        Dict[str, bool]: each list's name, mapped to True if it always has
        a first item.
    """
    lists: Dict[str, bool] = {}
    for spec in objects:
        name = str(getattr(spec, "name", "") or "")
        if not name.isidentifier() or not str(getattr(spec, "type", "")).endswith(
            "List"
        ):
            continue
        params = dict(getattr(spec, "params", None) or {})
        lists[name] = params.get("there_are_any") is True or bool(
            params.get("target_number")
        )
    return lists


def attachment_reference(expression: str, item_lists: Mapping[str, bool]) -> str:
    """Point an attachment field at a list item that may not exist.

    A form with room for four children shouldn't break when the user has two.
    `children[3].name` raises an error when there is no fourth child, unless
    the attachment has `skip undefined` on, which an author may well turn off.
    `children.item(3).name` gathers the list and then reads as blank instead.
    A list that always has a first item keeps its plain `[0]`.

    Args:
        expression (str): the Python expression for one attachment field.
        item_lists (Mapping[str, bool]): from :func:`lists_that_may_run_short`.

    Returns:
        str: the expression, reading the list through `.item()` if needed.
    """
    match = INDEXED_LIST_REFERENCE.match(expression)
    if not match or match.group(1) not in item_lists:
        return expression
    name, index = match.group(1), int(match.group(2))
    if index == 0 and item_lists[name]:
        return expression
    return f"{name}.item({index}){expression[match.end():]}"


def _guard_indexed_reference(line: str, known_lists: Container[str]) -> str:
    """Wrap an interview order line that reaches past the first list item.

    A form with a `users1_email` field wants a second user's email, but the
    interview shouldn't force someone to add a second user just to get through
    the order block. `users[1].email` becomes::

        if users.number() > 1:
          users[1].email

    Args:
        line (str): one line of the interview order block.
        known_lists (Container[str]): names the interview gathers as lists.

    Returns:
        str: the line, guarded if it needed guarding.
    """
    match = INDEXED_LIST_REFERENCE.match(line)
    if not match:
        return line
    list_name, index = match.group(1), int(match.group(2))
    if index < 1 or list_name not in known_lists:
        return line
    return f"if {list_name}.number() > {index}:\n  {line}"


def _with_progress_markers(entries: List[Tuple[str, bool]]) -> List[str]:
    """Interleave ``set_progress()`` calls through an interview order block.

    The percentage is derived from how far through the screens each marker
    actually sits, so the bar climbs steadily instead of stalling: the old
    version added a fixed increment sized for more steps than it ever emitted,
    which left a twenty-screen interview showing 66% on its last question.

    Progress tops out around 90 because the screens are not the whole interview
    -- the signature flow and the download screen still follow, and the download
    screen sets ``progress: 100`` itself.
    """
    screen_positions = [
        index for index, (_, is_screen) in enumerate(entries) if is_screen
    ]
    total_screens = len(screen_positions)

    # A progress step every 5 screens, unless the interview is short.
    screen_divisor = 5 if total_screens > 20 else 3
    markers: Dict[int, int] = {}
    if total_screens > screen_divisor:
        last_value = 0
        for screens_so_far, entry_index in enumerate(screen_positions):
            if not screens_so_far or screens_so_far % screen_divisor:
                continue
            value = round(screens_so_far / total_screens * 90)
            if value <= last_value:
                continue
            markers[entry_index] = value
            last_value = value

    lines: List[str] = []
    for index, (line, _is_screen) in enumerate(entries):
        if index in markers:
            lines.append(f"set_progress({markers[index]})")
        lines.append(line)
    return lines


def _is_signature_only_collection(collection: "ParentCollection") -> bool:
    """True for review-screen entries that only exist to be signed.

    Signatures and ``signature_date`` are gathered by
    ``basic_questions_signature_flow`` immediately before the download screen, so
    an "Edit" link for them on the review screen would either be overwritten
    moments later or let someone change a date they never picked.
    """
    if collection.var_type != "primitive":
        return False
    return all(
        (getattr(field, "group", None) == DAFieldGroup.SIGNATURE)
        or getattr(field, "final_display_var", "") == "signature_date"
        for field in collection.fields
    )


class ParentCollection(object):
    """A ParentCollection is "highest" level of data structure containing some DAField.
    For example, the parent collection for `users[0].name.first` is `users`, since that is the list
    that contains the user object of the `name` attribute that we are referencing.

    Some other examples: `trial_court` is the parent of `trial_court.division`, and for primitive
    variables like `my_string`, the parent collection is just `my_string`.

    The parent collection is useful for review screens, where we want to group related fields
    """

    def __init__(
        self,
        var_name: str,
        var_type: str,
        fields: List[DAField],
        custom_plurals: Iterable[str],
    ):
        """Constructor:
        @param var_name: the name of this parent collection variable
        @param var_type: the type of this parent collection variable. Can be 'list', 'object', or 'primitive'
        @param fields: the DAFields that all share this parent collection variable
        """
        self.var_name = var_name
        self.fields = fields
        self.attribute_map = {}
        self.var_type = var_type
        self.custom_plurals = custom_plurals
        # this base var is more complex than a simple primitive type
        if self.var_type != "primitive":
            for field in self.fields:
                if field.final_display_var.endswith(".address_block()"):
                    self.attribute_map["name"] = ("name_full()", "name.first")
                plain_att, disp_att, settable_att = field._get_attributes()
                if plain_att:
                    self.attribute_map[plain_att] = (disp_att, settable_att)

    def table_page(self) -> str:
        # TODO: migrate to Mako format
        if self.var_type != "list":
            return ""
        content = """table: {var_name}.table
rows: {var_name}
columns:
{all_columns}
edit:
{settable_list}
confirm: True
"""
        all_columns = ""
        settable_list = ""
        for att, disp_and_set in self.attribute_map.items():
            all_columns += "  - {0}: |\n".format(att.capitalize().replace("_", " "))
            all_columns += (
                '      row_item.{0} if defined("row_item.{1}") else ""\n'.format(
                    disp_and_set[0], disp_and_set[1]
                )
            )
            settable_list += "  - {}\n".format(disp_and_set[1])
        if len(self.attribute_map) == 0:
            all_columns += "  - Name: |\n"
            all_columns += "      row_item\n"
            settable_list += "  True\n"
        return content.format(
            var_name=self.var_name,
            all_columns=all_columns.rstrip("\n"),
            settable_list=settable_list.rstrip("\n"),
        )

    def full_display(self) -> str:
        settable_var = self.fields[0].get_settable_var()
        parent_var = DAField._get_parent_variable(
            settable_var, custom_plurals=self.custom_plurals
        )[0]
        # NOTE: we rely on the "stock" full_display map here
        return substitute_suffix(parent_var)


def _docx_list_completion_specs(interview: "DAInterview") -> List[_ListCompletionSpec]:
    """Find lists whose DOCX references require more than one item attribute.

    ``ALPeopleList`` normally considers an item complete after its name is
    gathered.  A DOCX can also print attributes such as birthdate, email, or a
    custom value.  In that case the generated interview needs an explicit
    completion rule so gathering the list reaches every value the template
    uses.
    """
    loop_attributes = getattr(interview.all_fields, "docx_loop_attributes", {})
    specs: List[_ListCompletionSpec] = []
    for collection in interview.all_fields.find_parent_collections():
        if collection.var_type != "list" or not collection.var_name.isidentifier():
            continue
        supported: Set[str] = set()
        first_item_fields: Dict[str, DAField] = {}
        for item in collection.fields:
            if getattr(item, "source_document_type", "") != "docx":
                continue
            if getattr(item, "field_type", None) in {"code", "skip", "skip this field"}:
                continue
            _plain, _display, settable = item._get_attributes()
            # Signatures belong to the signing step at the end, not to
            # gathering the list.  The group can't tell: people's signatures
            # are moved to the built-ins along with their names.
            if not settable or settable.split(".")[-1] == "signature":
                continue
            supported.add(settable)
            if (
                getattr(item, "group", None) == DAFieldGroup.CUSTOM
                and item.get_settable_var() == f"{collection.var_name}[0].{settable}"
            ):
                first_item_fields.setdefault(settable, item)
        # Only loop-derived references have a generic question for every item.
        # Explicit positions such as ``children[0].school`` must not turn into
        # ``children[i].school``: a different position may never define it.
        attributes = tuple(
            attribute
            for attribute in loop_attributes.get(collection.var_name, [])
            if attribute in supported
        )
        if len(attributes) > 1:
            specs.append(
                _ListCompletionSpec(
                    collection.var_name,
                    attributes,
                    tuple(
                        first_item_fields[attribute]
                        for attribute in attributes
                        if attribute in first_item_fields
                    ),
                )
            )
    return specs


def _configure_list_completions(
    objects: Sequence[_PersonObjectSpec],
    completions: Sequence[_ListCompletionSpec],
) -> Tuple[List[_PersonObjectSpec], List[_ListCompletionSpec]]:
    """Add ``complete_attribute`` to matching lists and return active rules.

    A list that already names another ``complete_attribute`` keeps it as the
    first step of the generated rule, so nothing it used to gather is lost.
    """
    by_name = {completion.name: completion for completion in completions}
    configured: List[_PersonObjectSpec] = []
    active: List[_ListCompletionSpec] = []
    for obj in objects:
        params = dict(obj.params)
        completion = by_name.get(obj.name)
        if completion and obj.type.endswith("List"):
            existing = params.get("complete_attribute")
            if isinstance(existing, str) and existing not in (
                "complete",
                *completion.attributes,
            ):
                completion = replace(
                    completion, attributes=(existing, *completion.attributes)
                )
            params["complete_attribute"] = "complete"
            active.append(completion)
        configured.append(_PersonObjectSpec(obj.name, obj.type, params))
    return configured, active


def docx_list_completion_yaml(completion: _ListCompletionSpec) -> str:
    """Render the code block that gathers every DOCX-used item attribute."""
    lines = [
        "---",
        f"id: {completion.name} item is complete",
        "code: |",
    ]
    lines.extend(
        f"  {completion.name}[i].{attribute}" for attribute in completion.attributes
    )
    lines.append(f"  {completion.name}[i].complete = True")
    return "\n".join(lines) + "\n"


def _without_list_item_fields(
    screens: Iterable[Union["DAQuestion", "DAField"]],
    completions: Sequence[_ListCompletionSpec],
) -> List[Union["DAQuestion", "DAField"]]:
    """Leave out what a list's completion rule already asks for every item.

    Without this the first child's school sits on a screen of its own, asked
    before the interview has even asked whether there are any children. The
    per-item question asks it for the first child along with the others.
    Screens are copied, never edited, so the author's own screens stay as they
    are.
    """
    covered = {
        f"{completion.name}[0].{attribute}"
        for completion in completions
        for attribute in completion.attributes
    }
    asked_per_item = {
        field.get_settable_var()
        for completion in completions
        for field in completion.item_fields
    }
    kept: List[Union["DAQuestion", "DAField"]] = []
    for screen in screens:
        field_list = getattr(screen, "field_list", None)
        if isinstance(screen, DAQuestion) and field_list:
            remaining = [
                field
                for field in field_list
                if field.get_settable_var() not in asked_per_item
            ]
            if len(remaining) == len(field_list):
                kept.append(screen)
            elif remaining:
                trimmed = copy.copy(screen)
                trimmed.field_list = remaining
                kept.append(trimmed)
            continue
        # A built-in such as `children[0].birthdate` in the interview order;
        # `children.gather()` now gets it for every child
        if isinstance(screen, DAField) and screen.trigger_gather() in covered:
            continue
        kept.append(screen)
    return kept


def list_item_variable(completion: _ListCompletionSpec, variable: str) -> str:
    """``children[0].school`` -> ``children[i].school`` for a per-item question."""
    return re.sub(
        r"\b" + re.escape(completion.name) + r"\[0\]",
        completion.name + "[i]",
        variable,
    )


def list_item_label(field: "DAField") -> str:
    """A label for a per-item question that doesn't name the first item."""
    label = str(getattr(field, "label", "") or "")
    if label and not re.search(r"\[\d+\]", label):
        return label
    attribute = field.get_settable_var().split("].", 1)[-1]
    return attribute.replace(".", " ").replace("_", " ").capitalize()


class DAFieldList(DAList):
    """A DAFieldList contains multiple DAFields."""

    def init(self, **kwargs):
        super().init(**kwargs)
        self.object_type = DAField
        self.auto_gather = False
        self.complete_attribute = "complete"
        self.docx_loop_attributes = {}
        self.initializeAttribute(
            "custom_people_plurals", DADict.using(auto_gather=False, gathered=True)
        )

    def add_generation_note(self, note: str) -> None:
        """Record advice for the author's generation report."""
        if not hasattr(self, "generation_notes"):
            self.generation_notes = []
        self.generation_notes.append(note)

    def notes_for_author(self) -> List[str]:
        """The generation notes, plus advice on the fields as they ended up."""
        notes = list(getattr(self, "generation_notes", []))
        for field in self.elements:
            if hasattr(field, "merged_checkbox_set_from") and (
                _current_field_type(field) == "multiple choice checkboxes"
            ):
                notes.append(
                    f"{field.merged_checkbox_set_from}: the boxes "
                    f"{', '.join(field.raw_field_names)} were combined into one "
                    f"checkboxes question, {field.variable}. If the form allows "
                    "only one of them, change it to radio buttons."
                )
        return notes

    @property
    def exhibit_documents(self) -> List[str]:
        """The AssemblyLine exhibit documents a DOCX refers to (`x.exhibits`)."""
        return sorted(
            {
                field.exhibit_document
                for field in self.elements
                if getattr(field, "exhibit_document", None)
            }
        )

    def __str__(self) -> str:
        return docassemble.base.functions.comma_and_list(
            map(lambda x: "`" + x.variable + "`", self.complete_elements())
        )

    def consolidate_yesnos(self) -> None:
        """Combines separate yes/no questions into a single variable, and writes back out to the yes
        and no variables"""
        yesno_map: Dict[str, Any] = defaultdict(list)
        mark_to_remove: List[int] = []
        for idx, field in enumerate(self.elements):
            if not field.variable.endswith("_yes") and not field.variable.endswith(
                "_no"
            ):
                continue

            if len(yesno_map[field.variable_name_guess]) == 1:
                yesno_map[field.variable_name_guess][0].mark_as_paired_yesno(
                    field.raw_field_names
                )
            yesno_map[field.variable_name_guess].append(field)

            if len(yesno_map[field.variable_name_guess]) > 1:
                mark_to_remove.append(idx)

        self.delitem(*mark_to_remove)
        self.there_are_any = len(self.elements) > 0

    def consolidate_repeated_rows(self) -> None:
        """Turn a PDF's numbered rows into lists. See :mod:`.repeated_rows`.

        Runs after people are recognized, so only fields still left as plain
        variables are considered. Each family's fields read their item, the
        list joins the interview's lists, and the family is kept so the
        interview can declare, ask about and overflow it.
        """
        candidates = [
            field
            for field in self.elements
            if getattr(field, "source_document_type", "") == "pdf"
            and getattr(field, "group", None) == DAFieldGroup.CUSTOM
            and field.final_display_var == field.variable
            and not field.is_option_group()
        ]
        taken = (
            {field.variable for field in self.elements}
            | set(_AL_MANAGED_OBJECTS)
            | set(self.custom_people_plurals.values())
            | set(generator_constants.RESERVED_PLURALIZERS_MAP.values())
        )
        by_variable = {field.variable: field for field in candidates}
        people = (
            set(self.custom_people_plurals.keys())
            | set(self.custom_people_plurals.values())
            | set(generator_constants.RESERVED_PLURALIZERS_MAP.keys())
            | set(generator_constants.RESERVED_PLURALIZERS_MAP.values())
        )
        families = find_row_families(
            [field.variable for field in candidates], taken, people
        )
        if not hasattr(self, "row_families"):
            self.row_families = []
        for family in families:
            datatypes: Dict[str, str] = {}
            for variable, expression in family.variables.items():
                field = by_variable[variable]
                field.final_display_var = expression
                field.group = DAFieldGroup.BUILT_IN
                field.row_list = family.list_name
                field.row_index = int(expression.split("[", 1)[1].split("]", 1)[0])
                attribute = expression.split("].", 1)[1] if "]." in expression else ""
                guess = _current_field_type(field)
                field.row_money = attribute in MONEY_ATTRIBUTES or guess == "currency"
                datatypes.setdefault(
                    attribute, "currency" if field.row_money else guess
                )
            self.custom_people_plurals[family.stem] = family.list_name
            self.row_families.append((family, datatypes))

    def link_other_details(self) -> None:
        """Show an "Other: please explain" field only when "Other" is chosen.

        A form's `type_of_proceeding_other` box only means something when the
        `proceeding_is_other` box is ticked. A quarter of the fields in
        published interviews have a `show if`; drafts had none. Each text field
        whose name says "other" is tied to the "other" choice that shares a
        word with it (or sits right before it), so it is shown only when that
        choice is made and left blank in the document otherwise.
        """
        fields = list(self.custom())
        controllers: List[Tuple[int, Set[str], Any, str]] = []
        for position, field in enumerate(fields):
            field_type = _current_field_type(field)
            variable = field.final_display_var
            if set(_name_words(field.variable)) & _NEGATING_WORDS:
                # `do_not_know_of_other_case` turns things off, not on
                continue
            if field_type == "yesno" and "other" in _name_words(field.variable):
                controllers.append(
                    (position, _topic_words(field.variable))
                    + _show_if_condition(variable, field_type)
                )
                continue
            if field_type not in (
                "multiple choice checkboxes",
                "multiple choice radio",
            ):
                continue
            options = [
                str(option) for option in getattr(field, "choice_options", []) or []
            ]
            other_options = [o for o in options if o.lower() == "other"] or [
                o for o in options if "other" in _name_words(o)
            ]
            for option in other_options[:1]:
                controllers.append(
                    (position, _topic_words(field.variable))
                    + _show_if_condition(variable, field_type, option)
                )

        for position, field in enumerate(fields):
            field_type = _current_field_type(field)
            if field_type not in ("text", "area") or not _names_an_other_detail(
                field.variable
            ):
                continue
            words = _topic_words(field.variable)
            best = None
            for c_position, c_words, show_if, shown_when in controllers:
                if c_position == position:
                    continue
                shared = len(words & c_words)
                adjacent = c_position == position - 1
                if not shared and not adjacent:
                    continue
                rank = (shared, adjacent, -abs(position - c_position))
                if best is None or rank > best[0]:
                    best = (rank, c_position, show_if, shown_when)
            if best is None:
                continue
            _rank, c_position, show_if, shown_when = best
            field.show_if = show_if
            field.shown_when = shown_when
            field.shown_after = fields[c_position].variable

    def mark_money_after_printed_dollar_signs(self, document: Any) -> None:
        """Note which money fields the PDF already prints a "$" in front of.

        Those are filled with `thousands()`, since `currency()` would print a
        second "$". See :func:`.pdf_layout.fields_after_a_dollar_sign`.
        """
        # Any one-line box can have a "$" printed before it; one that does
        # holds money even if its name, like `vehicle_pv_1`, doesn't say so
        money = {
            field.raw_field_names[0]: field
            for field in self.elements
            if field.field_type_guess in ("currency", "text")
            and getattr(field, "pdf_location", None)
            and getattr(field, "source_document_type", "") == "pdf"
        }
        if not money:
            return
        try:
            marked = fields_after_a_dollar_sign(
                document.path(),
                [
                    (name, field.pdf_location[0], field.pdf_location[1])
                    for name, field in money.items()
                ],
            )
        except Exception as exc:
            log(f"Couldn't read the text around {document.filename}'s fields: {exc!r}")
            return
        for name in marked:
            money[name].pdf_prints_dollar_sign = True
            money[name].field_type_guess = "currency"

    def _merge_into_choice(
        self,
        members: Sequence["DAField"],
        variable: str,
        options: Sequence[str],
        field_type: str,
    ) -> List[int]:
        """Make `members` one choice question; return the indexes to remove.

        The first field becomes the question and every PDF box keeps its place
        in `option_values`, so the attachment ticks the right one.
        """
        first = members[0]
        first.variable = variable
        first.final_display_var = variable
        first.variable_name_guess = variable.replace("_", " ").capitalize()
        first.field_type_guess = field_type
        if hasattr(first, "field_type"):
            first.field_type = field_type
            first.label = first.variable_name_guess
        first.choice_options = []
        first.option_values = {}
        raw_names: List[str] = []
        for member, option in zip(members, options):
            first.choice_options.append(option)
            for raw_name in member.raw_field_names:
                first.option_values[raw_name] = option
                raw_names.append(raw_name)
        first.raw_field_names = raw_names
        if hasattr(first, "field_type"):
            first.choices = first.choices_string()
        return [self.elements.index(member) for member in members[1:]]

    def consolidate_checkbox_sets(self, filename: str = "") -> None:
        """Combine a run of checkboxes that share a name into one question.

        `notice_type_mail`, `notice_type_in_person` and `notice_type_email` are
        three boxes for one question. Authors of 39 real forms combined boxes
        like these by hand, and in 35 of them the boxes shared a name prefix
        like this. They become one `notice_type` checkboxes question, and each
        box reads its own key, like a `parent+option` group.

        Checkboxes never lose an answer even when the form only allows one, so
        that is the type used; a note tells the author to make it a radio if
        only one box may be ticked. Only boxes next to each other merge, and the
        shared part has to name a topic: `has_car` and `has_bank_account` stay
        separate questions.
        """
        taken = {field.variable for field in self.elements}
        candidates = [
            field
            for field in self.elements
            if getattr(field, "source_document_type", "") == "pdf"
            and getattr(field, "group", None) == DAFieldGroup.CUSTOM
            and field.field_type_guess == "yesno"
            and not getattr(field, "paired_yesno", False)
            and not field.is_option_group()
            and field.final_display_var == field.variable
        ]

        runs: List[Tuple[str, List[DAField]]] = []
        for field in candidates:
            if runs:
                prefix, members = runs[-1]
                shared = _shared_name_prefix(
                    prefix or members[0].variable, field.variable
                )
                if shared and (not prefix or shared == prefix):
                    runs[-1] = (shared, members + [field])
                    continue
            runs.append(("", [field]))

        mark_to_remove: List[int] = []
        for prefix, members in runs:
            variable = prefix.rstrip("_")
            if len(members) < 2 or variable in taken or not variable.isidentifier():
                continue
            options = [member.variable[len(prefix) :] for member in members]
            if _options_are_parallel_questions(options):
                continue
            mark_to_remove += self._merge_into_choice(
                members, variable, options, "multiple choice checkboxes"
            )
            taken.add(variable)
            # See notes_for_author()
            members[0].merged_checkbox_set_from = filename
        self.delitem(*mark_to_remove)
        self.there_are_any = len(self.elements) > 0

    def consolidate_options(self) -> None:
        """Combine `parent+option` fields into one multiple-choice variable.

        A form that has separate checkboxes for each way of serving papers can
        name them `service_method+by_mail`, `service_method+in_hand` and so on.
        Those are three PDF fields but one question, so they collapse into a
        single `service_method` variable whose choices are the options. Each
        original field keeps its place in `option_values` so the attachment can
        tick the right box.
        """
        option_map: Dict[str, DAField] = {}
        mark_to_remove: List[int] = []
        for idx, field in enumerate(self.elements):
            if not hasattr(field, "option_value"):
                continue
            first_field = option_map.get(field.variable)
            if first_field is None:
                option_map[field.variable] = field
                continue
            if field.option_value not in first_field.choice_options:
                first_field.choice_options.append(field.option_value)
            first_field.option_values.update(field.option_values)
            first_field.raw_field_names += field.raw_field_names
            mark_to_remove.append(idx)

        self.delitem(*mark_to_remove)
        self.there_are_any = len(self.elements) > 0

    def consolidate_radios(self) -> None:
        """Combines separate radio buttons into a single variable"""
        radio_map: Dict[str, Any] = defaultdict(list)
        mark_to_remove: List[int] = []
        for idx, field in enumerate(self.elements):
            if field.field_type_guess != "multiple choice radio":
                continue
            if hasattr(field, "option_values"):
                # Already grouped by name; its choices are not PDF export values
                continue

            if len(radio_map[field.variable_name_guess]) > 0:
                radio_map[field.variable_name_guess][0].choice_options.append(
                    field.export_value
                )
            radio_map[field.variable_name_guess].append(field)

            if len(radio_map[field.variable_name_guess]) > 1:
                mark_to_remove.append(idx)

        self.delitem(*mark_to_remove)
        self.there_are_any = len(self.elements) > 0

    def consolidate_duplicate_fields(self, document_type: str = "pdf") -> None:
        """Removes all duplicate fields from a PDF (docx's are handled elsewhere) that really just
        represent a single variable, leaving one remaining field that writes all of the original vars
        """
        if document_type.lower() == "docx":
            return

        field_map: Dict[str, DAField] = {}
        mark_to_remove: List[int] = []
        for idx, field in enumerate(self.elements):
            if field.final_display_var in field_map.keys():
                field_map[field.final_display_var].mark_with_duplicate(
                    field.raw_field_names
                )
                field_map[field.final_display_var].source_template_types.extend(
                    getattr(field, "source_template_types", [])
                )
                mark_to_remove.append(idx)
            else:
                field_map[field.final_display_var] = field
        self.delitem(*mark_to_remove)
        self.there_are_any = len(self.elements) > 0

    def cross_template_type_warnings(self) -> List[str]:
        """Warn when same-named fields from different templates infer unlike types."""
        warnings = []
        for field in self.elements:
            sources = getattr(field, "source_template_types", [])
            by_type: Dict[str, Set[str]] = defaultdict(set)
            for filename, guessed_type, raw_name in sources:
                by_type[str(guessed_type)].add(str(filename))
            if len(by_type) < 2:
                continue
            source_details = "; ".join(
                f"{', '.join(sorted(filenames))} ({guessed_type})"
                for guessed_type, filenames in sorted(by_type.items())
            )
            warnings.append(
                f"The field `{field.final_display_var}` appears in multiple templates "
                f"with different inferred types: {source_details}. The generated "
                "interview uses one question for this shared variable; review the "
                "field type and rename one field in its source template if they need "
                "different answers."
            )
        return warnings

    def merged_fields(self) -> List[DAField]:
        """Fields that more than one differently-named PDF field collapsed into.

        FormFyxer's normalization is deliberately aggressive, so two fields the
        author meant to keep apart can come back with the same name and end up
        writing to a single variable. Repeats of one field -- the `__0`/`__1`
        multiple-appearance names -- are not merges and are excluded.
        """
        merged = []
        for field in self.elements:
            distinct = {
                remove_multiple_appearance_indicator(varname(raw_name))
                for raw_name in getattr(field, "raw_field_names", [])
            }
            if len(distinct) > 1:
                merged.append(field)
        return merged

    def find_parent_collections(
        self, skip_skipped_and_code_fields: bool = True
    ) -> List[ParentCollection]:
        """Gets all of the individual ParentCollections from the DAFields in this list.

        Args:
            skip_skipped_and_code_fields: if True, skips fields that are marked as "skip this field" or "code",
                which are not fields that should be on the review screen
        """
        parent_coll_map = defaultdict(list)
        for field in [
            field
            for field in self.elements
            if not hasattr(field, "field_type")
            or (
                not skip_skipped_and_code_fields
                or not field.field_type in ["skip this field", "code"]
            )
        ]:
            parent_var_and_type = DAField._get_parent_variable(
                field.final_display_var,
                custom_plurals=self.custom_people_plurals.values(),
            )
            if getattr(field, "standalone_address", None):
                parent_var_and_type = (field.standalone_address, "standalone_address")
            parent_coll_map[parent_var_and_type].append(field)

        return [
            ParentCollection(
                var_and_type[0],
                var_and_type[1],
                fields,
                self.custom_people_plurals.values(),
            )
            for var_and_type, fields in parent_coll_map.items()
        ]

    def review_collections(
        self, screen_order: Optional[Sequence[Any]] = None
    ) -> List[ParentCollection]:
        """The parent collections a review screen should offer, in asking order.

        ``find_parent_collections`` groups fields by parent but hands them back in
        whatever order the fields happen to sit in the field list, which is not the
        order the interview asks for them. Sorting by first appearance in
        ``screen_order`` means the review screen reads like a recap of what the user
        just did rather than an arbitrary list.
        """
        collections = [
            collection
            for collection in self.find_parent_collections()
            if not _is_signature_only_collection(collection)
            # Exhibits print as a list object; AssemblyLine's upload screens
            # are where they get changed
            and not all(
                getattr(field, "exhibit_document", None) for field in collection.fields
            )
        ]
        if not screen_order:
            return collections

        # Number every field in the order it is asked, so collections sort by
        # their position *within* a screen too, not just by which screen they
        # landed on.
        position: Dict[str, int] = {}
        for screen in screen_order:
            fields = screen.field_list if hasattr(screen, "field_list") else [screen]
            for field in fields:
                variable = getattr(field, "variable", None)
                if variable and variable not in position:
                    position[variable] = len(position)
        unplaced = len(position)

        def sort_key(collection: ParentCollection) -> Tuple[int, str]:
            positions = [
                position[field.variable]
                for field in collection.fields
                if getattr(field, "variable", None) in position
            ]
            return (min(positions) if positions else unplaced, collection.var_name)

        return sorted(collections, key=sort_key)

    def add_fields_from_file(self, document: Union[DAFile, DAFileList]) -> None:
        """
        Given a DAFile or DAFileList, process the raw fields in each file and
        add to the current list. Deduplication happens after every field is
        added.
        """
        if isinstance(document, DAFileList):
            for document in document:
                self.add_fields_from_file(document)
            return None

        if document.filename.lower().endswith("pdf"):
            document_type = "pdf"
        elif document.filename.lower().endswith("docx"):
            document_type = "docx"
        else:
            raise Exception(
                f"{document.filename} doesn't appear to be a PDF or DOCX file. Check the filename extension."
            )

        boolean_fields: Set[str] = set()
        type_hints: Dict[str, str] = {}
        choice_hints: Dict[str, Tuple[str, List[str]]] = {}
        if document_type == "docx":
            # Read the template once so the variables and the "used as a
            # condition" hints come from the same pass over the text
            docx_text = docx_template_text(document.path())
            all_fields: Iterable = docx_variables_in_order(docx_text)
            if not hasattr(self, "docx_loop_attributes"):
                # A DAFieldList pickled before this attribute existed
                self.docx_loop_attributes = {}
            for list_name, attributes in get_docx_loop_attribute_hints(
                docx_text
            ).items():
                saved = self.docx_loop_attributes.setdefault(list_name, [])
                saved.extend(
                    attribute for attribute in attributes if attribute not in saved
                )
            boolean_fields = get_docx_boolean_variables(docx_text)
            type_hints = get_docx_function_type_hints(docx_text)
            choice_hints = get_docx_choice_hints(docx_text)
            for included in DOCX_INCLUDED_TEMPLATE.findall(docx_text):
                # The interview fails to assemble without the included file
                self.add_generation_note(
                    f"{document.filename} includes {included} with "
                    "include_docx_template(). Add that file to the package's "
                    "templates, or the document can't be assembled."
                )
            checkbox_roots = {
                name
                for name, (kind, _values) in choice_hints.items()
                if kind == "checkboxes"
            }
            # Each ticked box is one key of the checkbox answer, not a question
            all_fields = [
                field
                for field in all_fields
                if re.sub(r"\[.*", "", field) not in checkbox_roots
                or not STRING_KEYED_VARIABLE.match(field)
            ]
            all_fields += sorted(checkbox_roots - set(all_fields))
            # `{% for exhibit in exhibits %}{{ exhibit.filename }}` loops over
            # uploads; asking for `exhibits[0].filename` as text broke the
            # interview, so ask for the files themselves
            uploads = {
                match.group(1)
                for field in all_fields
                for match in [DOCX_UPLOADED_FILE_ATTRIBUTE.match(field)]
                if match
            }
            all_fields = [
                field
                for field in all_fields
                if not DOCX_UPLOADED_FILE_ATTRIBUTE.match(field)
                or field.split("[", 1)[0] not in uploads
            ]
            all_fields += sorted(uploads - set(all_fields))
            for upload in uploads:
                type_hints[upload] = "file"
            # Declared as an ALIndividual and asked as a yes/no question, an
            # exhibit document crashed the interview (`.exhibits` undefined)
            exhibit_documents = {
                match.group(1)
                for field in all_fields
                for match in [DOCX_EXHIBIT_ATTRIBUTE.match(field)]
                if match
            }
            all_fields = [
                field for field in all_fields if not DOCX_EXHIBIT_ATTRIBUTE.match(field)
            ] + sorted(name + ".exhibits" for name in exhibit_documents)
        else:
            all_fields = list(get_fields(document))

        one_based_names: Dict[str, str] = {}
        if document_type == "pdf":
            one_based_names, zero_based_prefixes = one_based_field_names(
                [
                    (split_option_field_name(field[0]) or (field[0],))[0]
                    for field in all_fields
                ]
            )
            for prefix in zero_based_prefixes:
                self.add_generation_note(
                    f"{document.filename} numbers {prefix} from 0, so its "
                    f"{prefix}0 fields were read as the first of the {prefix}. "
                    "Check that the people line up in the generated interview."
                )

        if document_type == "pdf":
            # Use pikepdf to get more info about each field
            pike_fields: Dict = {}
            pike_obj = Pdf.open(document.path())
            if (
                hasattr(pike_obj.Root, "AcroForm")
                and pike_obj.Root.AcroForm.Fields
                and isinstance(pike_obj.Root.AcroForm.Fields, Iterable)
            ):
                for pike_info in pike_obj.Root.AcroForm.Fields:
                    pike_fields[str(pike_info.T)] = pike_info
            pike_obj.close()
            for pdf_field_tuple, pike_info in zip_longest(all_fields, pike_fields):
                pdf_field_name = pdf_field_tuple[0]
                if not remove_multiple_appearance_indicator(varname(pdf_field_name)):
                    # A field with no usable name can't be filled from an
                    # attachment, and became `signature:` with no variable
                    self.add_generation_note(
                        f"{document.filename} has a field with no usable name "
                        f"({pdf_field_name!r}); it was left out. Rename it in the "
                        "PDF to fill it in."
                    )
                    continue
                if pdf_field_name in pike_fields:
                    pike_info = pike_fields[pdf_field_name]
                    # PDF fields have bit flags that set specific options. The 17th bit (or hex
                    # 10000) on Buttons says it's a "push button", that "does not retain a
                    # permanent value" (e.g. a "Print this PDF" button.) They generally aren't
                    # really fields, and don't play well with PDF editing tools. Just skip them.
                    if (
                        hasattr(pike_info, "FT")
                        and hasattr(pike_info, "Ff")
                        and pike_info.FT == "/Btn"
                        and bool(pike_info.Ff & 0x10000)
                    ):
                        continue

                new_field: DAField = self.appendObject()
                new_field.source_document_type = "pdf"

                # Built-in fields and signatures don't get custom questions written
                if is_reserved_label(pdf_field_name):
                    new_field.group = DAFieldGroup.BUILT_IN
                elif len(pdf_field_tuple) > 4 and pdf_field_tuple[4] == "/Sig":
                    new_field.group = DAFieldGroup.SIGNATURE
                else:
                    new_field.group = DAFieldGroup.CUSTOM

                # This function determines what type of variable
                # we're dealing with
                new_field.fill_in_pdf_attributes(
                    pdf_field_tuple, self.custom_people_plurals, one_based_names
                )
                # Some PDFs declare the field type on a parent field, so a
                # drop-down can reach us looking like plain text. pikepdf sees
                # the type the PDF actually recorded.
                if (
                    pdf_field_name in pike_fields
                    and hasattr(pike_fields[pdf_field_name], "FT")
                    and str(pike_fields[pdf_field_name].FT) == "/Ch"
                ):
                    new_field.pdf_field_type = "/Ch"
                    new_field.mark_type_not_handled()
                new_field.source_template_types = [
                    (
                        str(document.filename),
                        str(new_field.field_type_guess),
                        str(pdf_field_name),
                    )
                ]
                if new_field.group == DAFieldGroup.BUILT_IN:
                    new_field.label = new_field.variable_name_guess
        else:
            # if this is a docx, fields are a list of strings, not a list of tuples
            for field in all_fields:
                new_field = self.appendObject()
                new_field.source_document_type = "docx"
                if matching_reserved_names({field}):
                    new_field.group = DAFieldGroup.RESERVED
                elif exhibit := DOCX_EXHIBIT_ATTRIBUTE.match(field):
                    # AssemblyLine's exhibit questions ask for the uploads
                    new_field.group = DAFieldGroup.BUILT_IN
                    new_field.exhibit_document = exhibit.group(1)
                elif is_reserved_docx_label(field):
                    new_field.group = DAFieldGroup.BUILT_IN
                elif field.endswith(".signature"):
                    new_field.group = DAFieldGroup.SIGNATURE
                else:
                    new_field.group = DAFieldGroup.CUSTOM
                new_field.fill_in_docx_attributes(
                    field,
                    used_as_condition=field in boolean_fields,
                    type_hint=type_hints.get(field),
                    choice_hint=(
                        choice_hints.get(field)
                        if new_field.group == DAFieldGroup.CUSTOM
                        else None
                    ),
                )
                new_field.source_template_types = [
                    (
                        str(document.filename),
                        str(new_field.field_type_guess),
                        str(field),
                    )
                ]
                if new_field.group in [DAFieldGroup.BUILT_IN, DAFieldGroup.RESERVED]:
                    new_field.label = new_field.variable_name_guess

        # A checkbox bearing this ambiguous label is still a checkbox.
        for field in self.elements:
            if field.final_display_var == "trial_court_circuit" and getattr(
                field, "field_type_guess", "text"
            ) not in {"text", "area"}:
                field.group = DAFieldGroup.CUSTOM

        self.consolidate_options()
        self.consolidate_radios()
        self.consolidate_duplicate_fields(document_type)
        self.consolidate_yesnos()
        if document_type == "pdf":
            self.consolidate_checkbox_sets(document.filename)
            self.mark_money_after_printed_dollar_signs(document)

    def ask_about_fields(self) -> List[dict]:
        """
        Return a list of Docassemble fields that ask the user to verify type and
        label each "custom" field in the field list
        """
        return [
            item
            for item in chain.from_iterable(
                [field.user_ask_about_field() for field in self.custom()]
            )
        ]

    def matching_pdf_fields_from_file(self, document: DAFile) -> List[str]:
        """
        Helper function for generating an attachment block in Docassemble YAML
        file.

        Provided a DAFile, will return either the intersection of fields that
        are contained in both the DAFile and the DAFieldList, or if the file is a
        DOCX, immediately returns an empty list.
        """
        matches: list = []
        if not document.mimetype == "application/pdf":
            return matches
        document_fields = get_fields(document)
        document_fields = [item[0] for item in document_fields]
        for field in self:
            if set(field.raw_field_names).intersection(document_fields):
                matches.append(field)
        return matches

    def get_person_candidates(
        self,
        undefined_person_prefixes=generator_constants.UNDEFINED_PERSON_PREFIXES,
        people_suffixes=generator_constants.PEOPLE_SUFFIXES,
        people_suffixes_map=generator_constants.PEOPLE_SUFFIXES_MAP,
        reserved_person_pluralizers_map=generator_constants.RESERVED_PERSON_PLURALIZERS_MAP,
        reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
        reserved_whole_words=generator_constants.RESERVED_WHOLE_WORDS,
        custom_only=False,
    ) -> Set[str]:
        """
        Identify the field names that appear to represent people in the list of
        string fields pulled from docx/PDF. Exclude people we know
        are singular Persons (such as trial_court).

        Guessed prefixes are screened by :func:`unlikely_person_prefix`, and a
        prefix that only :func:`person_prefix_needs_corroboration` accepts has
        to turn up with two different person-ish suffixes before it counts.
        """
        people_vars = reserved_person_pluralizers_map.values()
        people = set()
        # guessed prefix -> the distinct person-ish suffixes seen for it
        guessed: Dict[str, Set[str]] = defaultdict(set)
        suffixes_to_use = [
            suffix
            for suffix in people_suffixes_map
            if not custom_only or suffix != "_name"
        ]
        match_pdf_person_suffixes = r"(.+?)(?:(" + "$)|(".join(suffixes_to_use) + "$))"
        for field in self:
            # fields are currently tuples for PDF and strings for docx
            file_type = field.source_document_type
            if file_type == "pdf":
                # map_raw_to_final_display will only transform names that are built-in to the constants
                field_to_check = map_raw_to_final_display(
                    field.variable, custom_people_plurals_map=self.custom_people_plurals
                )
            else:
                field_to_check = field.variable
            # Exact match
            if field_to_check in reserved_whole_words:
                # `user_preferred_language` means what it says; the trailing
                # `_language` is not evidence of a `user_preferred` person
                continue
            if field_to_check in people_vars:
                people.add(field_to_check)
            elif field_to_check in undefined_person_prefixes:
                pass  # Do not ask how many there will be about a singluar person
            elif file_type == "docx" and (
                "[" in field_to_check or "." in field_to_check
            ):
                # Check for a valid Python identifier before brackets or .
                match_with_brackets_or_attribute = r"([A-Za-z_]\w*)((\[.*)|(\..*))"
                matches = re.match(match_with_brackets_or_attribute, field_to_check)
                if matches:
                    if matches.groups()[0] in undefined_person_prefixes:
                        # Ignore singular objects like trial_court
                        pass
                    # Is the name before attribute/index a predetermined person?
                    elif matches.groups()[0] in people_vars:
                        people.add(matches.groups()[0])
                    # Maybe this is the singular version of a person's name?
                    elif matches.groups()[0] in reserved_person_pluralizers_map.keys():
                        people.add(reserved_person_pluralizers_map[matches.groups()[0]])
                    else:
                        # This will be reached only for a DOCX and we decided to make
                        # custom people all be plural. So we ALWAYS strip off the leading
                        # index, like [0].name.first
                        possible_suffix = re.sub(r"^\[\d+\]", "", matches.groups()[1])
                        # Look for suffixes normally associated with people like .name.first for a DOCX
                        if possible_suffix in people_suffixes:
                            guessed[matches.groups()[0]].add(possible_suffix)
            elif file_type == "pdf":
                # If it's a PDF name that wasn't transformed by map_raw_to_final_display, do one last check
                # regex to check for matching suffixes, and catch things like mailing_address_address
                # instead of just _address_address, if the longer one matches
                matches = re.match(match_pdf_person_suffixes, field_to_check)
                if matches:
                    if not matches.groups()[0] in undefined_person_prefixes:
                        # Skip pre-defined but singular objects since they are not "people" that
                        # need to turn into lists.
                        # currently this is only trial_court
                        # Trailing digits and underscores are an index, not part
                        # of the name: `dependent_1_age` is about `dependent`
                        prefix = re.sub(r"[_\d]+$", "", matches.groups()[0])
                        suffix = field_to_check[len(matches.groups()[0]) :]
                        guessed[prefix].add(suffix)

        for prefix, suffixes_seen in guessed.items():
            # Service labels describe an event as often as a person. They may
            # extend an established person, but do not establish one alone.
            if all(
                suffix.startswith(("_service_", ".service_"))
                for suffix in suffixes_seen
            ):
                continue
            if unlikely_person_prefix(prefix):
                continue
            if person_prefix_needs_corroboration(prefix) and len(suffixes_seen) < 2:
                continue
            people.add(prefix)

        # A prefix like `from` (from a `from_phone` PDF field) is a Python
        # keyword, and one like `list` or `nav` is already taken by Python or
        # Docassemble, so neither can be the name of a person list
        people = {
            person
            for person in people
            if person.isidentifier() and not matching_reserved_names({person})
        }
        if custom_only:
            return people - set(reserved_pluralizers_map.values())
        else:
            return people - (set(reserved_pluralizers_map.values()) - set(people_vars))

    def _guess_people_quantities(
        self,
        reserved_person_pluralizers_map=generator_constants.RESERVED_PERSON_PLURALIZERS_MAP,
    ) -> Dict[str, str]:
        """Estimate the quantity of each person type by scanning field index values.

        Examines each field's ``final_display_var`` for patterns like
        ``users[0].name.first`` or ``children[1].name.last``.  The maximum
        0-based index found per person type determines the quantity:
        index == 0 → ``"one"``, index >= 1 → ``"more"``.

        People the author marked themselves count too. A form with
        ``patient1_name_first`` and ``patient2_name_first`` says just as
        plainly that there can be more than one patient as ``users2_name_first``
        says there can be more than one user, and without this the generated
        ``objects`` block leaves the list unconfigured.

        Returns:
            A dict mapping canonical person name → ``"one"`` or ``"more"``.
            Person types with no indexed fields are omitted, and so are lists
            a DOCX only loops over.
        """
        known_plurals = set(reserved_person_pluralizers_map.values()) | set(
            self.custom_people_plurals.values()
        )
        max_indices: Dict[str, int] = {}
        for field_item in self:
            display_var = getattr(field_item, "final_display_var", None) or ""
            match = re.match(r"^([A-Za-z_]\w*)\[(\d+)\]", display_var)
            if not match:
                continue
            prefix = match.group(1)
            index = int(match.group(2))
            canonical = reserved_person_pluralizers_map.get(prefix, prefix)
            if canonical not in known_plurals:
                continue
            if canonical not in max_indices or index > max_indices[canonical]:
                max_indices[canonical] = index
        # A DOCX that loops over a list prints however many items there are.
        # Its `[0]` stands for every item, not for a list of exactly one.
        looped = set(getattr(self, "docx_loop_attributes", {}))
        return {
            person: ("one" if max_idx == 0 else "more")
            for person, max_idx in max_indices.items()
            if max_idx > 0 or person not in looped
        }

    def _is_single_docx_person(self, name: str) -> bool:
        """True if a DOCX template only ever refers to `name` as one person.

        `{{ requestor.name.full() }}` is a single person, not a list: declaring
        `requestor` as an `ALPeopleList` made `requestor.address` impossible to
        look up and the interview failed (found running a draft on a server).
        A person a PDF names, or a template indexes, stays a list.
        """
        uses = [
            field
            for field in self.elements
            if field.variable == name
            or field.variable.startswith(name + ".")
            or field.variable.startswith(name + "[")
            or field.variable.startswith(name + "_")
        ]
        # A bare reference prints the same singleton's name; it is not evidence
        # of a list. Require at least one dotted reference and reject any index.
        return any(field.variable.startswith(name + ".") for field in uses) and all(
            getattr(field, "source_document_type", "") == "docx"
            and (field.variable == name or field.variable.startswith(name + "."))
            for field in uses
        )

    def mark_people_as_builtins(self, people_list: Iterable[str]) -> None:
        """Scan the list of fields and see if any of them should be renamed
        or marked as built-ins given the list of new, custom prefixes."""
        # The prefix regex takes its first match. Inferred names come from a
        # set, so match patient_agent before patient. Keep explicit precedence.
        if isinstance(people_list, (set, frozenset)):
            people_list = sorted(people_list, key=lambda name: (-len(name), name))
        else:
            people_list = list(people_list)
        singleton_names = {
            name for name in people_list if self._is_single_docx_person(name)
        }
        for field in self:
            if field.variable in singleton_names:
                field.singleton_person = field.variable
        self.custom_people_plurals = {
            var_name: var_name
            for var_name in people_list
            if not self._is_single_docx_person(var_name)
        }
        # A custom person counted from 0 (`guardian0_name`) is respelled the
        # one-based way, as the built-in people were when the PDF was read
        one_based_names, zero_based_prefixes = one_based_field_names(
            [field.variable for field in self if field.source_document_type == "pdf"],
            reserved_prefixes=people_list,
            reserved_pluralizers_map={},
        )
        for prefix in zero_based_prefixes:
            self.add_generation_note(
                f"{prefix} is numbered from 0, so the {prefix}0 fields were read "
                f"as the first of the {prefix}. Check that the people line up in "
                "the generated interview."
            )
        for field in self:
            if field.variable == "trial_court_circuit" and getattr(
                field, "field_type_guess", "text"
            ) not in {"text", "area"}:
                continue
            if field.source_document_type == "pdf":
                if is_reserved_label(field.variable, reserved_prefixes=people_list):
                    field.group = DAFieldGroup.BUILT_IN
                    field.label = field.variable_name_guess
                    field.variable = one_based_names.get(field.variable, field.variable)
                    # Try checking to see if the custom prefix + predefined suffixes
                    # result in a new variable name
                    new_potential_name = map_raw_to_final_display(
                        field.variable,
                        document_type=field.source_document_type,
                        reserved_prefixes=people_list,
                        custom_people_plurals_map=self.custom_people_plurals,
                    )
                    if new_potential_name != field.variable:
                        field.final_display_var = new_potential_name
            elif is_reserved_docx_label(
                field.variable, reserved_pluralizers_map=dict(enumerate(people_list))
            ):
                field.group = DAFieldGroup.BUILT_IN
                field.label = field.variable_name_guess

        # This treats all fields as PDF fields, which should be a reasonable
        # restriction on how people write DOCX variable names
        self.consolidate_duplicate_fields()

    def auto_mark_people_as_builtins(self):
        """Mark the people the field names imply, without asking anyone.

        This is what "I'm feeling lucky", the REST API, the editor's
        new-project upload and `generate_interview_from_path` all rely on:
        nobody confirms the guess, so whatever it decides ships in the
        generated interview.

        `custom_only=True` is the stricter reading -- a lone `X_name` field is
        not enough on its own, since that turns a single text field into a list
        of people to gather. Everything else the guess has to clear lives in
        `get_person_candidates`.
        """
        self.mark_people_as_builtins(self.get_person_candidates(custom_only=True))

    def auto_label_fields(self):
        for field in self.elements:
            field.field_type = (
                field.field_type_guess if hasattr(field, "field_type_guess") else "text"
            )
            field.label = field.variable_name_guess
            # The wizard's "Options" box starts from the template's own choices
            if field.field_type in CHOICE_FIELD_TYPES and not hasattr(field, "choices"):
                field.choices = field.choices_string()

    def builtins(self):
        """Returns "built-in" fields, including ones the user indicated contain
        custom person-prefixes"""
        # Can't use .filter() because that would create new intrinsicNames
        return [
            item
            for item in self.elements
            if hasattr(item, "group") and item.group == DAFieldGroup.BUILT_IN
        ]

    def reserved(self):
        """Returns "reserved" fields that aren't supposed to ever be asked
        or triggered in the interview order block.
        """
        return [
            item
            for item in self.elements
            if hasattr(item, "group") and item.group == DAFieldGroup.RESERVED
        ]

    def built_in_signature_triggers(self) -> List[str]:
        return [
            field.trigger_gather(custom_plurals=self.custom_people_plurals.values())
            for field in self.builtins()
            if field.trigger_gather(
                custom_plurals=self.custom_people_plurals.values()
            ).endswith(".signature")
        ]

    def signatures(self) -> List[DAField]:
        """Returns all signature fields in list"""
        return [
            item
            for item in self.elements
            if hasattr(item, "group") and item.group == DAFieldGroup.SIGNATURE
        ]

    def custom_signatures(self) -> List[DAField]:
        """Returns signatures that aren't builtin and aren't a part of people.
        These signatures need new signature blocks in the resulting interview."""
        return [
            item
            for item in self.elements
            if (
                hasattr(item, "group")
                and item.group == DAFieldGroup.SIGNATURE
                and not item.trigger_gather(
                    custom_plurals=self.custom_people_plurals.values()
                ).endswith(".signature")
            )
        ]

    def custom(self) -> List[DAField]:
        """Returns the fields that can be assigned to screens and which will require
        custom labels"""
        return [
            item
            for item in self.elements
            if not hasattr(item, "group") or item.group == DAFieldGroup.CUSTOM
        ]

    def remove_incorrect_names(self) -> None:
        """
        If any fields have invalid variable names, remove them from the DAField list.
        """
        to_remove = [
            item for item in self.elements if bad_name_reason(item) is not None
        ]
        for val in to_remove:
            self.remove(val)

    def skip_fields(self) -> List[DAField]:
        return [
            item
            for item in self.elements
            if hasattr(item, "field_type") and item.field_type == "skip this field"
        ]

    def code_fields(self) -> List[DAField]:
        return [
            item
            for item in self.elements
            if hasattr(item, "field_type") and item.field_type == "code"
        ]

    def has_addendum_fields(self) -> bool:
        return any(
            field
            for field in self
            if hasattr(field, "send_to_addendum") and field.send_to_addendum
        )

    def addendum_fields(self) -> List[DAField]:
        return [
            field
            for field in self
            if hasattr(field, "send_to_addendum") and field.send_to_addendum
        ]

    def hook_after_gather(self):
        for field in self.elements:
            if not hasattr(field, "group"):
                field.group = DAFieldGroup.CUSTOM


class DAQuestion(DAObject):
    """
    A block in a Docassemble interview YAML file that represents a question screen
    """

    def init(self, *pargs, **kwargs):
        super().init(*pargs, **kwargs)
        self.initializeAttribute("field_list", DAFieldList)
        # Ensure list-collect bookkeeping variables always exist, even before
        # the question is complete or any fields are selected.
        self.field_list.gathered = False
        self.field_list.there_are_any = False
        self.field_list.there_is_another = False

    @property
    def complete(self) -> bool:
        self.question_text
        # see https://github.com/SuffolkLITLab/docassemble-ALWeaver/issues/783
        # We no longer expose this option to use a "continue button field" on a
        # regular question page. User can still manually add this in Playground.
        self.has_mandatory_field = True  # Means at least one question is required. If False, we add a continue button field
        if self.is_informational_screen:
            self.field_list.clear()
            self.field_list.gathered = True

        # Simplify the abstraction
        if not self.has_mandatory_field or self.is_informational_screen:
            # assigning continue button field name here is messy
            self.needs_continue_button_field = True
        else:
            self.needs_continue_button_field = False
        return True


class DAQuestionList(DAList):
    """This represents a list of DAQuestions."""

    def init(self, **kwargs):
        super().init(**kwargs)
        self.object_type = DAQuestion
        self.complete_attribute = "complete"

    def all_fields_used(self, all_fields: Optional[List] = None) -> set:
        """This method is used to help us iteratively build a list of fields that have already been assigned to a
        screen/question. It makes sure the fields aren't displayed to the Weaver user on multiple screens.
        It will also filter out fields that shouldn't appear on any screen based on the field_type if the optional
        parameter "all_fields" is provided.
        """
        fields = set()
        for question in self.elements:
            if hasattr(question, "field_list"):
                for field in question.field_list.elements:
                    if (
                        not hasattr(field, "group")
                        or field.group == DAFieldGroup.CUSTOM
                    ):
                        fields.add(field)
        if all_fields:
            fields.update(
                [
                    field
                    for field in all_fields
                    if field.field_type in ["code", "skip this field"]
                ]
            )
        return fields

    def interview_order_list(
        self,
        all_fields: DAFieldList,
        screens: Optional[List[Union["DAQuestion", "DAField"]]] = None,
        sections: Optional[List[str]] = None,
        set_progress=True,
    ) -> List[str]:
        """
        Creates a list of fields for use in creating an interview order block.
        Fairly opinionated/tied to current expectations of AssemblyLine.
        """
        if not screens:
            screens = list(self)

        # Each entry is (line, counts_as_a_screen).  Only the screens count
        # toward progress; navigation and bookkeeping lines do not.
        logic_list: List[Tuple[str, bool]] = []
        name_address_dependencies = {}
        for field in all_fields.builtins():
            if field.final_display_var.endswith(".address_block()"):
                person = field.final_display_var[: -len(".address_block()")]
                match = INDEXED_LIST_REFERENCE.match(person)
                name_address_dependencies[field.trigger_gather()] = (
                    match.group(1) + ".gather()" if match else person + ".name.first"
                )

        saved_answer_name_flag = False
        current_section: Optional[str] = None
        for index, question in enumerate(screens):
            if sections and index < len(sections):
                section_id = str(sections[index] or "").strip()
                if section_id and section_id != current_section:
                    logic_list.append((f'nav.set_section("{section_id}")', False))
                    current_section = section_id
            if (
                isinstance(question, DAQuestion)
                and question.type == "question"
                and (
                    question.needs_continue_button_field
                    or hasattr(question, "field_list")
                    and question.field_list
                )
            ):
                # TODO(bryce): make OOP: don't refer to question.type
                # Add the first field in every question to our logic tree
                # This can be customized to control the order of questions later
                if question.needs_continue_button_field:
                    logic_list.append((varname(question.question_text), True))
                else:
                    logic_list.append(
                        (
                            question.field_list[0].trigger_gather(
                                custom_plurals=all_fields.custom_people_plurals.values()
                            ),
                            True,
                        )
                    )
            else:
                # it's a built-in field OR a signature, not a question block
                trigger_gather = question.trigger_gather(
                    custom_plurals=all_fields.custom_people_plurals.values()
                )
                if not (
                    question in all_fields.builtins()
                    and trigger_gather.endswith(".signature")
                ):
                    if trigger_gather in name_address_dependencies:
                        name_trigger = name_address_dependencies[trigger_gather]
                        if (name_trigger, True) not in logic_list:
                            logic_list.append((name_trigger, True))
                    logic_list.append((trigger_gather, True))
                    # set the saved answer name so it includes the user's name in saved
                    # answer list
                    # NOTE: this is redundant now that we have a custom interview list, but leaving for now
                    if (
                        trigger_gather == "users.gather()"
                        and not saved_answer_name_flag
                    ):
                        logic_list.append(("set_parts(subtitle=str(users))", False))
                        saved_answer_name_flag = True

        unique_entries: List[Tuple[str, bool]] = []
        seen_non_nav: Set[str] = set()
        for line, is_screen in logic_list:
            if line.startswith('nav.set_section("'):
                # A section whose screens all deduplicated away leaves its
                # `nav.set_section` stranded next to the following section's.
                if unique_entries and unique_entries[-1][0].startswith(
                    'nav.set_section("'
                ):
                    unique_entries[-1] = (line, False)
                else:
                    unique_entries.append((line, False))
                continue
            if line in seen_non_nav:
                continue
            seen_non_nav.add(line)
            unique_entries.append((line, is_screen))
        while unique_entries and unique_entries[-1][0].startswith('nav.set_section("'):
            unique_entries.pop()

        known_lists = set(generator_constants.RESERVED_PLURALIZERS_MAP.values()) | set(
            all_fields.custom_people_plurals.values()
        )
        unique_entries = [
            (_guard_indexed_reference(line, known_lists), is_screen)
            for line, is_screen in unique_entries
        ]

        if not set_progress:
            return [line for line, _ in unique_entries]
        return _with_progress_markers(unique_entries)


class DADataType(Enum):
    TEXT = "text"
    AREA = "area"
    YESNO = "yesno"
    NOYES = "noyes"
    YESNORADIO = "yesnoradio"
    NOYESRADIO = "noyesradio"
    YESNOWIDE = "yesnowide"
    NOYESWIDE = "noyeswide"
    NUMBER = "number"
    INTEGER = "integer"
    CURRENCY = "currency"
    EMAIL = "email"
    DATE = "date"
    FILE = "file"
    RADIO = "radio"
    COMBOBOX = "combobox"
    CHECKBOXES = "checkboxes"


FieldTypeToken = Literal[
    "text",
    "area",
    "yesno",
    "noyes",
    "yesnoradio",
    "noyesradio",
    "yesnowide",
    "noyeswide",
    "number",
    "integer",
    "currency",
    "email",
    "date",
    "file",
    "radio",
    "combobox",
    "checkboxes",
    "dropdown",
    "multiple choice radio",
    "multiple choice checkboxes",
    "multiple choice dropdown",
    "multiple choice combobox",
    "code",
    "skip",
    "skip this field",
    "skip_this_field",
]

FieldTypeInput = Union[DADataType, FieldTypeToken]

Field = TypedDict(
    "Field",
    {
        "label": NotRequired[Optional[str]],
        "field": NotRequired[Optional[str]],
        "datatype": NotRequired[Optional[FieldTypeInput]],
        "field_type": NotRequired[Optional[FieldTypeInput]],
        "input_type": NotRequired[Optional[FieldTypeInput]],
        "input type": NotRequired[Optional[FieldTypeInput]],
        "default": NotRequired[Optional[Any]],
        "value": NotRequired[Optional[Any]],
        "code": NotRequired[Optional[Any]],
        "maxlength": NotRequired[Optional[int]],
        "choices": NotRequired[Optional[Sequence[str]]],
        "min": NotRequired[Optional[Union[int, float]]],
        "max": NotRequired[Optional[Union[int, float]]],
        "step": NotRequired[Optional[Union[int, float]]],
        "required": NotRequired[Optional[bool]],
    },
    total=False,
)

# Legacy shorthand shape: {"Label": "variable_name"}.
LabeledFieldMapping = Mapping[str, str]

FieldDefinition = Union[Field, LabeledFieldMapping]

Screen = TypedDict(
    "Screen",
    {
        "continue_button_field": NotRequired[Optional[str]],
        "continue button field": NotRequired[Optional[str]],
        "question": NotRequired[Optional[str]],
        "subquestion": NotRequired[Optional[str]],
        "fields": NotRequired[Optional[List[FieldDefinition]]],
    },
    total=False,
)


class DAInterview(DAObject):
    """
    This class is a container for the various questions and metadata
    associated with an interview.
    """

    def init(self, *pargs, **kwargs):
        super().init(*pargs, **kwargs)
        self.initializeAttribute("questions", DAQuestionList)
        self.initializeAttribute("all_fields", DAFieldList.using(auto_gather=False))

    def has_unassigned_fields(self) -> bool:
        return len(
            self.questions.all_fields_used(all_fields=self.all_fields.custom())
        ) < len(self.all_fields.custom())

    def _referenced_objects(self) -> Tuple[Set[str], Set[str]]:
        """Names the generated interview actually treats as objects.

        Everything the review screens, tables and interview order block reference
        comes from :meth:`DAFieldList.find_parent_collections`, so that is the
        authoritative answer to "what did we turn into an object?".  Returns a
        ``(lists, singletons)`` pair: names used as ``x.gather()`` / ``x[0].attr``
        and names used as ``x.attr`` respectively.
        """
        lists: Set[str] = set()
        singletons: Set[str] = set()
        for collection in self.all_fields.find_parent_collections():
            var_name = collection.var_name
            if collection.var_type == "list":
                if var_name.isidentifier():
                    lists.add(var_name)
            elif "." in var_name:
                root = var_name.split(".", 1)[0]
                if root.isidentifier() and not keyword.iskeyword(root):
                    singletons.add(root)
        return lists, singletons

    def _guess_objects_list(self) -> List[_PersonObjectSpec]:
        """Build an objects list for the generated interview using field analysis heuristics.

        Mirrors the person candidate consolidation logic in assembly_line.yml and
        adds quantity guessing from field index numbers.  Always includes ``users``.

        Every name the interview gathers as a list gets an entry, so a variable
        like ``my_user[0].name.last`` can never end up referenced without a
        matching ``objects`` block.  Conversely, a person the heuristics guessed
        at but that no field actually uses as a list (a lone ``inspector_name``
        text field, say) is dropped rather than declared and left unused.
        """
        referenced_lists, referenced_singletons = self._referenced_objects()

        person_candidates: Set[str] = set(self.all_fields.get_person_candidates())
        person_candidates.add("users")

        # Mirror defendants/plaintiffs → other_parties consolidation (assembly_line.yml:1910-1922)
        if (
            "defendants" in person_candidates and "plaintiffs" in person_candidates
        ) or (
            "respondents" in person_candidates and "petitioners" in person_candidates
        ):
            person_candidates.add("other_parties")

        # `users` and `other_parties` back AssemblyLine's own party logic, so they
        # are declared whether or not a field mentions them directly.
        person_candidates = (person_candidates & referenced_lists) | (
            {"users", "other_parties"} & person_candidates
        )
        person_candidates |= referenced_lists
        person_candidates -= _AL_MANAGED_OBJECTS

        singletons = referenced_singletons - _AL_MANAGED_OBJECTS - person_candidates

        quantities = self.all_fields._guess_people_quantities()

        result: List[_PersonObjectSpec] = []
        for person in sorted(person_candidates):
            quantity = quantities.get(person)
            if quantity == "one":
                params: Dict[str, Any] = {"ask_number": True, "target_number": 1}
            elif quantity == "more":
                params = {"there_are_any": True}
            else:
                params = dict(_PERSON_DEFAULT_PARAMS.get(person, {}))
            result.append(_PersonObjectSpec(name=person, params=params))
        for singleton in sorted(singletons):
            result.append(_PersonObjectSpec(name=singleton, type="ALIndividual"))
        for document in self.all_fields.exhibit_documents:
            # Like a row family below: this declaration replaces any guess
            result = [existing for existing in result if existing.name != document]
            result.append(
                _PersonObjectSpec(
                    name=document,
                    type="ALExhibitDocument",
                    params={
                        "title": exhibit_document_title(document),
                        "filename": document,
                        "include_table_of_contents": True,
                        "include_exhibit_cover_pages": True,
                        "add_page_numbers": True,
                    },
                )
            )
        for family, _datatypes in getattr(self.all_fields, "row_families", []):
            row_params: Dict[str, Any] = {"complete_attribute": "complete"}
            if family.object_type == "DAList":
                row_params = {"object_type": _BareName("DAObject"), **row_params}
            elif family.uses_al_income:
                row_params = {"ask_number": True, **row_params}
            spec = _PersonObjectSpec(
                name=family.list_name, type=family.object_type, params=row_params
            )
            result = [existing for existing in result if existing.name != spec.name]
            result.append(spec)
        declared = {spec.name for spec in result} | _AL_MANAGED_OBJECTS
        for name, holds_objects in sorted(self._referenced_dicts().items()):
            if name in declared:
                continue
            dict_params: Dict[str, Any] = {"auto_gather": False, "gathered": True}
            if holds_objects:
                dict_params = {"object_type": _BareName("DAObject"), **dict_params}
            result.append(
                _PersonObjectSpec(name=name, type="DADict", params=dict_params)
            )
        for name, object_type in getattr(self, "object_types", {}).items():
            result = [spec for spec in result if spec.name != name]
            result.append(_PersonObjectSpec(name=name, type=object_type))
        return result

    def apply_object_types(self) -> None:
        """Apply explicit standalone address types before drafting questions.

        Dotted labels are accepted in PDF and DOCX. For PDFs, an explicitly
        declared address also accepts ``property_address_city`` and
        ``property_address_block``. Declarations win over person heuristics.
        """
        object_types = getattr(self, "object_types", {})
        for name, object_type in object_types.items():
            if not name.isidentifier() or keyword.iskeyword(name):
                raise ValueError(
                    "Object types require a top-level Python variable name"
                )
            if name in _AL_MANAGED_OBJECTS:
                raise ValueError(f"AssemblyLine manages {name}")
            if object_type != "ALAddress":
                raise ValueError(
                    "object_types currently supports standalone ALAddress declarations"
                )
            for field in self.all_fields:
                raw = field.variable
                display = field.final_display_var
                if field.source_document_type == "pdf":
                    for original in field.raw_field_names:
                        dotted = remove_multiple_appearance_indicator(original)
                        if re.fullmatch(
                            re.escape(name)
                            + r"\.(?:[A-Za-z_]\w*|(?:block|line_one|line_two|on_one_line)\(\))",
                            dotted,
                        ):
                            display = dotted
                            break
                if field.source_document_type == "pdf" and raw.startswith(name + "_"):
                    suffix = raw[len(name) :]
                    mapped = generator_constants.PEOPLE_SUFFIXES_MAP.get(
                        "_address" + suffix
                    )
                    if mapped:
                        display = name + mapped[len(".address") :]
                # The untyped DOCX extractor treats `.address` as a person's
                # address object. Here it is the ALAddress's street string.
                if (
                    field.source_document_type == "docx"
                    and display == name + ".address.address"
                ):
                    display = name + ".address"
                if display == name:
                    display = name + ".block()"
                supported = {
                    "address",
                    "unit",
                    "city",
                    "state",
                    "zip",
                    "country",
                    "block()",
                    "line_one()",
                    "line_two()",
                    "on_one_line()",
                }
                if display.startswith(name + "."):
                    # Extra attributes still belong to the declared address.
                    field.final_display_var = display
                    if display[len(name) + 1 :] in supported:
                        field.standalone_address = name
                        field.singleton_person = None
                        field.group = DAFieldGroup.BUILT_IN
                    else:
                        field.group = DAFieldGroup.CUSTOM
            self.all_fields.custom_people_plurals = {
                singular: plural
                for singular, plural in self.all_fields.custom_people_plurals.items()
                if singular != name
                and plural != name
                and any(
                    field.final_display_var.startswith(plural + "[")
                    for field in self.all_fields
                )
            }

        # Authored screens own separate DAField instances. Keep their labels
        # and input settings while applying the same explicit output mapping.
        by_variable = {field.variable: field for field in self.all_fields}
        for question in self.questions:
            for field in question.field_list:
                mapped = by_variable.get(field.variable)
                if mapped is not None and getattr(mapped, "standalone_address", None):
                    field.final_display_var = mapped.final_display_var
                    field.standalone_address = mapped.standalone_address
                    field.singleton_person = None

    def _referenced_dicts(self) -> Dict[str, bool]:
        """Names the interview only ever looks up by a string key.

        `inspector_information['Zip']` needs `inspector_information` to exist as
        a dictionary before a question can set the key. Returns each such name,
        mapped to whether its entries carry attributes (`fees['Filing'].waive`),
        which needs the entries to be objects. A name that is also used on its
        own is left out: that is a checkbox group, not a lookup table.
        """
        plain_variables = {field.final_display_var for field in self.all_fields}
        dicts: Dict[str, bool] = {}
        for field in self.all_fields:
            match = STRING_KEYED_VARIABLE.match(field.final_display_var)
            if not match or match.group(1) in plain_variables:
                continue
            dicts[match.group(1)] = dicts.get(match.group(1), False) or bool(
                match.group(3)
            )
        return dicts

    def draft_screen_order(self, instanceName: str = "screen_order") -> DAList:
        """
        Create a draft screen order. We ask for the user's name first, then
        for each question screen, then the "built-in" fields.

        If the field has a duplicate "trigger gather" we only include it once.
        """
        screen_order = DAList(instanceName, auto_gather=False)
        builtins = []
        unique_fields = set()
        has_user = False
        for field in self.all_fields.builtins():
            # Don't add the users[0].signature field to this list
            if field.final_display_var == "users[0].signature":
                continue
            if field.trigger_gather() == "users.gather()":
                has_user = True
                user_field = field
                unique_fields.add(field.trigger_gather())
            if not field.trigger_gather() in unique_fields:
                unique_fields.add(field.trigger_gather())
                builtins.append(field)
        if has_user:
            screen_order.append(user_field)

        for question in self.questions:
            screen_order.append(question)

        screen_order.extend(builtins)
        screen_order.extend(self.all_fields.signatures())
        screen_order.gathered = True
        return screen_order

    def dependency_choices(self) -> List[str]:
        """The YAML includes this interview's jurisdiction and organization need.

        The choices are worked out from the jurisdiction given when the draft
        starts, but the state is often only known later, from AI drafting or
        the author. A Massachusetts draft without `al_massachusetts.yml` has a
        `trial_court` with no department or division, so the interview fails
        as soon as the form asks for one. The final state's jurisdiction
        packages are added here, with the state's default organization.
        """
        chosen: List[str] = []
        for choices in (
            getattr(self, "jurisdiction_choices", None),
            getattr(self, "org_choices", None),
        ):
            if choices is not None:
                chosen.extend(choices.true_values())
        chosen.extend(choice["include_name"] for choice in self._state_dependencies())
        return list(dict.fromkeys(chosen))

    def _state_dependencies(self) -> List[Dict[str, Any]]:
        """The final state's jurisdiction packages and default organization."""
        state = str(getattr(self, "state", "") or "").strip().lower()
        if not state:
            return []
        organizations = [
            choice
            for choice in get_full_dep_details("organization")
            if choice.get("default")
        ]
        return [
            choice
            for choice in get_full_dep_details("jurisdiction") + organizations
            if str(choice.get("state", "")).lower() == state
            and choice.get("include_name")
        ]

    def yaml_includes(self) -> List[str]:
        """Every YAML file the generated interview includes."""
        includes = list(get_yml_deps_from_choices(self.dependency_choices()))
        # Vehicles and assets use the questions ALToolbox writes for its own classes
        if any(
            family.uses_al_income
            for family, _datatypes in getattr(self.all_fields, "row_families", [])
        ):
            includes.append("docassemble.ALToolbox:al_income.yml")
        return includes

    def unasked_court_attributes(self) -> List[Tuple[str, str]]:
        """Court attributes the form uses that nothing else will ask about.

        AssemblyLine's own `trial_court` only has a name and address, so a
        form's division, department or county has no question unless a
        jurisdiction package like `al_massachusetts.yml` supplies one.

        Returns:
            List[Tuple[str, str]]: (label, variable) for each attribute.
        """
        includes = self.dependency_choices()
        has_court_details = any(
            choice.get("court_details") and choice.get("include_name") in includes
            for choice in get_full_dep_details("jurisdiction")
        )
        wanted = {
            "trial_court.department": "Department",
            "trial_court.division": "Division",
            "trial_court.address.county": "County",
        }
        if has_court_details:
            wanted = {}
        wanted["trial_court_circuit"] = "Circuit (leave blank if not applicable)"
        used = {
            substitute_suffix(field.final_display_var, {r"\(\)$": ""})
            for field in self.all_fields
            if field.group == DAFieldGroup.BUILT_IN
        }
        return [
            (label, variable) for variable, label in wanted.items() if variable in used
        ]

    def package_info(self) -> Dict[str, Any]:
        assembly_line_dep = "docassemble.AssemblyLine"
        if not hasattr(self, "dependencies"):
            self.dependencies: List[str] = []
        if not self.dependencies:
            self.dependencies = [assembly_line_dep]
        elif assembly_line_dep not in self.dependencies:
            self.dependencies.append(assembly_line_dep)
        for dependency in get_pypi_deps_from_choices(self.dependency_choices()):
            if dependency not in self.dependencies:
                self.dependencies.append(dependency)

        info: Dict[str, Union[str, List[str]]] = {}
        for field in [
            "interview_files",
            "template_files",
            "module_files",
            "static_files",
        ]:
            if field not in info:
                info[field] = list()
        info["dependencies"] = self.dependencies
        info["author_name"] = ""
        info["readme"] = ""
        info["description"] = self.title
        info["version"] = "1.0"
        info["license"] = "The MIT License"
        info["url"] = "https://courtformsonline.org"
        return info

    @property
    def package_title(self):
        return re.sub(r"\W|_", "", self.interview_label.title())

    def create_package(
        self,
        interview_mako_output: DAFileCollection,
        generate_download_screen: bool = True,
        output_file: Optional[DAFile] = None,
    ) -> DAFile:
        # 2. Build data for folders_and_files and package_info
        folders_and_files: Dict[str, List[Any]] = {
            "questions": [interview_mako_output],
            "modules": [],
            "static": [],
            "sources": [],
        }

        if generate_download_screen:
            if self.include_next_steps:
                folders_and_files["templates"] = [
                    self.instructions
                ] + self.uploaded_templates
            else:
                folders_and_files["templates"] = list(self.uploaded_templates)
        else:
            folders_and_files["templates"] = []

        package_info = self.package_info()

        if self.author and str(self.author).splitlines():
            # TODO(qs): is it worth ever adding email here?
            # It would conflict with listing multiple authors
            default_vals = {"author name and email": str(self.author).splitlines()[0]}
            package_info["author_name"] = default_vals["author name and email"]
        else:
            default_vals = {"author name and email": "author@example.com"}

        # 3. Generate the output package
        return create_package_zip(
            self.package_title,
            package_info,
            default_vals,
            folders_and_files,
            output_file,
        )

    def attachment_varnames(self) -> str:
        """The bundle elements: each template, then any exhibits the user uploads."""
        exhibits = self.all_fields.exhibit_documents
        if len(self.uploaded_templates) == 1:
            return comma_list([f"{self.interview_label }_attachment"] + exhibits)
        names = document_names(
            [document.filename for document in self.uploaded_templates]
        )
        return comma_list(
            [names[document.filename].variable for document in self.uploaded_templates]
            + exhibits
        )

    def _initialize_basic_attributes(
        self,
        url: Optional[str] = None,
        input_file: Optional[
            Union[DAFileList, DAFile, DAStaticFile, List[Union[DAFile, DAStaticFile]]]
        ] = None,
        title: Optional[str] = None,
        jurisdiction: Optional[str] = None,
        categories: Optional[str] = None,
        default_country_code: str = "US",
    ):
        """
        Set basic, fast attributes. Use this on the main thread before deferring
        heavy field processing to the background.
        """
        try:
            if user_logged_in():
                self.author = f"{user_info().first_name} {user_info().last_name}"
            else:
                self.author = "Court Forms Online"
        except:
            self.author = "Court Forms Online"
        if url:
            self._set_template_from_url(url)
        elif input_file:
            self._set_template_from_file(input_file)

        # Title extraction - very fast, safe to do on main thread
        _apply_title_to_interview(
            self, title or self._set_title(url=url, input_file=input_file)
        )
        self.description = self.title
        self.interview_label = self.short_filename.lower()

        # Heuristics-based attributes - all fast, no file access
        if jurisdiction:
            try:
                if jurisdiction.upper() in {
                    subdivision.code.split("-")[1]
                    for subdivision in pycountry.subdivisions.get(country_code="US")
                }:
                    self.jurisdiction = "NAM-US-US+" + jurisdiction.upper()
                    self.state = jurisdiction.upper()
                else:
                    self.jurisdiction = jurisdiction
                    self.state = jurisdiction
            except:
                self.jurisdiction = jurisdiction
                self.state = jurisdiction
        self.categories = DADict(auto_gather=False, gathered=True)
        self.categories["Other"] = False
        self.has_other_categories = False
        self.other_categories = ""
        self.original_form = ""
        self.help_page_url = ""
        self.help_page_title = ""
        self.help_source_text = ""
        self.use_llm_assist = False
        self.state = ""
        if categories:
            nsmi_tmp = (
                categories[1:-1].replace("'", "").strip()
            )  # they aren't valid JSON right now
            categories_tmp = nsmi_tmp.split(",")
            self.categories = DADict(
                elements={cat.strip(): True for cat in categories_tmp},
                auto_gather=False,
                gathered=True,
            )
            self.categories["Other"] = False
        self.typical_role = self._guess_role(self.title)
        self.form_type = self._guess_posture(self.title)
        self.jurisdiction_choices = get_matching_deps("jurisdiction", jurisdiction)
        self.org_choices = get_matching_deps("organization", jurisdiction)
        self.intro_prompt = self._guess_intro_prompt(self.title)
        self.court_related = not (self.form_type == "letter")
        self.getting_started = self._guess_getting_started(self.title)
        self.landing_page_url = ""
        self.efiling_enabled = False
        self.integrated_efiling = False
        self.integrated_email_filing = False
        self.requires_notarization = False
        self.unlisted = False
        self.footer = ""
        self.when_you_are_finished = ""
        self.allowed_courts = DADict(auto_gather=False, gathered=True)
        self.default_country_code = default_country_code
        self.output_mako_choice = "Default configuration:standard AssemblyLine"
        self.has_other_categories = False

    def _load_and_label_fields(self) -> None:
        """Fast field extraction and labeling. Safe to run on the main thread."""
        self._auto_load_fields()
        self.all_fields.auto_label_fields()
        self.all_fields.auto_mark_people_as_builtins()
        self.all_fields.consolidate_repeated_rows()
        self.all_fields.link_other_details()

    def _process_fields_and_group(
        self,
        interview_logic: Optional[List[Union[Dict, str]]] = None,
        screens: Optional[List[Screen]] = None,
    ):
        """
        Full field processing including slow grouping step.
        """
        self._load_and_label_fields()
        if interview_logic:
            self.interview_logic = interview_logic
        if screens:
            if not interview_logic:
                # using typing.cast to explicitly indicate a list of strings is OK for the interview_logic
                self.interview_logic = cast(
                    List[Union[Dict, str]], get_question_file_variables(screens)
                )
            self.create_questions_from_screen_list(screens)
        else:
            self.auto_group_fields()

    def auto_assign_attributes(
        self,
        url: Optional[str] = None,
        input_file: Optional[
            Union[DAFileList, DAFile, DAStaticFile, List[Union[DAFile, DAStaticFile]]]
        ] = None,
        title: Optional[str] = None,
        jurisdiction: Optional[str] = None,
        categories: Optional[str] = None,
        default_country_code: str = "US",
        interview_logic: Optional[List[Union[Dict, str]]] = None,
        screens: Optional[List[Screen]] = None,
    ):
        """
        Automatically assign interview attributes based on the template
        assigned to the interview object.
        To assist with "I'm feeling lucky" button.

        Args:
            url (Optional[str]): URL to a template file
            input_file (Optional[Union[DAFileList, DAFile, DAStaticFile]]): A file
                object
            title (Optional[str]): Title of the interview
            jurisdiction (Optional[str]): Jurisdiction of the interview
            categories (Optional[str]): Categories of the interview
            default_country_code (str): Default country code for the interview. Defaults to "US".
            interview_logic (Optional[List[Union[Dict, str]]]): Interview logic, represented as a tree
            screens (Optional[List[Dict]]): Interview screens, represented in the same structure as Docassemble's dictionary for a question block
        """
        self._initialize_basic_attributes(
            url=url,
            input_file=input_file,
            title=title,
            jurisdiction=jurisdiction,
            categories=categories,
            default_country_code=default_country_code,
        )
        self._process_fields_and_group(interview_logic=interview_logic, screens=screens)

    def auto_assign_attributes_fast(
        self,
        url: Optional[str] = None,
        input_file: Optional[
            Union[DAFileList, DAFile, DAStaticFile, List[Union[DAFile, DAStaticFile]]]
        ] = None,
        title: Optional[str] = None,
        jurisdiction: Optional[str] = None,
        categories: Optional[str] = None,
        default_country_code: str = "US",
    ):
        """Like auto_assign_attributes but skips grouping fields into screens.
        Use when LLM-based grouping will be done in a background task instead."""
        self._initialize_basic_attributes(
            url=url,
            input_file=input_file,
            title=title,
            jurisdiction=jurisdiction,
            categories=categories,
            default_country_code=default_country_code,
        )
        self._load_and_label_fields()
        self.questions.gathered = True

    def _llm_default_model(self) -> str:
        return _configured_llm_model()

    def _llm_structure_model(self) -> str:
        """The model for structure proposals, which needs more than labelling.

        The default drafting model echoed every field's own name back as its
        AssemblyLine label, so this one call defaults to a stronger model. Set
        `weaver structure model` under `assembly line` to use another.
        """
        return (
            get_config("assembly line", {}).get("weaver structure model")
            or "gpt-6-luna"
        )

    def _cached_template_context_text(self) -> str:
        template_fingerprints: List[Tuple[str, Optional[int], Optional[int]]] = []
        if hasattr(self, "uploaded_templates"):
            for template in self.uploaded_templates:
                path = ""
                mtime_ns: Optional[int] = None
                size: Optional[int] = None
                try:
                    path = str(template.path())
                    stat_result = os.stat(path)
                    mtime_ns = stat_result.st_mtime_ns
                    size = stat_result.st_size
                except OSError:
                    mtime_ns = None
                    size = None
                template_fingerprints.append((path, mtime_ns, size))

        cache_key = tuple(template_fingerprints)
        if getattr(
            self, "_llm_template_context_cache_key", None
        ) == cache_key and hasattr(self, "_llm_template_context_cache"):
            return str(getattr(self, "_llm_template_context_cache", "") or "")

        chunks: List[str] = []
        if hasattr(self, "uploaded_templates"):
            for template in self.uploaded_templates:
                extracted = ""
                try:
                    if template.filename.lower().endswith(".pdf"):
                        extracted = pdf_text(template.path())
                    elif template.filename.lower().endswith(".docx"):
                        extracted = docx2python(template.path()).text
                except Exception as exc:
                    log(
                        f"Failed to extract text from {template.filename}: {exc!r}",
                        "warning",
                    )
                    extracted = ""
                if extracted:
                    chunks.append(extracted)
                else:
                    if hasattr(template, "filename"):
                        log(
                            f"No text extracted from {template.filename} (file may be empty or unreadable)",
                            "warning",
                        )

        combined = "\n\n".join(chunks).strip()
        self._llm_template_context_cache_key = cache_key
        self._llm_template_context_cache = combined
        return combined

    def _llm_context_text(
        self, max_chars: int = 18000, skip_reference_site: bool = True
    ) -> str:
        chunks: List[str] = []
        template_text = self._cached_template_context_text()
        if template_text:
            chunks.append(template_text)
        if hasattr(self, "help_source_text") and self.help_source_text:
            chunks.append(str(self.help_source_text))
        if (
            not skip_reference_site
            and hasattr(self, "help_page_url")
            and self.help_page_url
        ):
            if not hasattr(self, "help_page_text"):
                self.help_page_text = _extract_help_page_text(str(self.help_page_url))
            if self.help_page_text:
                chunks.append(str(self.help_page_text))
        elif hasattr(self, "help_page_text") and self.help_page_text:
            # Use cached help_page_text if available
            chunks.append(str(self.help_page_text))
        full_text = "\n\n".join(chunks).strip()
        if len(full_text) > max_chars:
            return full_text[:max_chars]
        return full_text

    def _prefetch_reference_site(self) -> None:
        """Fetch and cache the help page content. This should be called in background tasks."""
        if (
            hasattr(self, "help_page_url")
            and self.help_page_url
            and not hasattr(self, "help_page_text")
        ):
            self.help_page_text = _extract_help_page_text(str(self.help_page_url))

    def llm_prefill_metadata(self, apply: bool = True) -> bool:
        llms = _load_llms_module()
        if not llms:
            log("LLM prefill_metadata skipped: llms module not available", "warning")
            return False
        context_text = self._llm_context_text()
        if not context_text:
            log(
                "LLM prefill_metadata skipped: no document context text extracted",
                "warning",
            )
            return False

        log(
            f"LLM prefill_metadata starting with {len(context_text)} chars of context",
            "info",
        )

        try:
            form_type_choices = _prompt_dict(
                "form_type_choices",
                {
                    "starts_case": "Starts a new court case",
                    "existing_case": "Filed in or responding to an existing court case",
                    "appeal": "Part of an appeal of a court case",
                    "letter": "Letter/correspondence",
                    "other_form": "Administrative or non-court form",
                    "other": "Other or unknown",
                },
            )
            role_choices = _prompt_dict(
                "role_choices",
                {
                    "plaintiff": "Most likely user is starting the case/request",
                    "defendant": "Most likely user is responding to a case/request",
                    "unknown": "Cannot confidently determine role from available text",
                },
            )
            form_type = _classify(
                llms,
                text=f"Title: {self.title}\n\n{context_text[:6000]}",
                choices=form_type_choices,
                default_response=getattr(self, "form_type", "other"),
                model=self._llm_default_model(),
            )
            role = _classify(
                llms,
                text=f"Title: {self.title}\n\n{context_text[:6000]}",
                choices=role_choices,
                default_response=getattr(self, "typical_role", "unknown"),
                model=self._llm_default_model(),
            )

            prompt_template = _prompt_str(
                "metadata_system_prompt",
                """
Return a JSON object with keys:
- intro_prompt (short action phrase, <= 60 chars)
- description (1-2 plain-language sentences)
- can_I_use_this_form (2-4 lines, plain language)
- getting_started (markdown text with short "Before you get started" and "When you are finished" lists)
- when_you_are_finished (2-5 plain-language lines about what to do after finishing)
- landing_page_url (optional https URL for the form's public landing page; return empty string if unknown)
- next_steps_document_title (single word like motion/petition/letter/form)
- next_steps_document_concept (single word like request/motion/petition/application/appeal)
- next_steps_help_organization (optional organization name)
- next_steps_help_url (optional https URL; may match help/landing page)
- next_steps_what_happens_next (2-5 lines; should align with when_you_are_finished)
- next_steps_what_can_decision_maker_do (2-5 lines)
- next_steps_what_happens_if_i_win (2-5 lines)

Use this title: {{TITLE}}
Predicted form_type: {{FORM_TYPE}}
Predicted role: {{ROLE}}
""".strip(),
            )
            if not getattr(self, "include_download_screen", True):
                prompt_template += (
                    "\n\nThis is a data-only survey with no downloadable form. "
                    "Do not say that the user can download a completed form. "
                    "Explain that the user can review and submit answers, which "
                    "will be saved."
                )
            prompt = (
                prompt_template.replace("{{TITLE}}", str(self.title))
                .replace("{{FORM_TYPE}}", str(form_type))
                .replace("{{ROLE}}", str(role))
            )
            drafted = llms.chat_completion(
                system_message=prompt,
                user_message=context_text[:12000],
                json_mode=True,
                model=self._llm_default_model(),
            )
            if isinstance(drafted, dict):
                drafted_title = _safe_short_label(str(drafted.get("title", "")), 100)
                intro_prompt = _safe_short_label(
                    str(drafted.get("intro_prompt", "")), 60
                )
                drafted_description = str(drafted.get("description") or "").strip()
                drafted_can_use = str(drafted.get("can_I_use_this_form") or "").strip()
                drafted_getting_started = str(
                    drafted.get("getting_started") or ""
                ).strip()
                drafted_when_finished = str(
                    drafted.get("when_you_are_finished") or ""
                ).strip()

                log(
                    f"LLM metadata response received: title={bool(drafted_title)}, getting_started={bool(drafted_getting_started)}, when_finished={bool(drafted_when_finished)}",
                    "info",
                )
                drafted_landing_page_url = str(
                    drafted.get("landing_page_url") or ""
                ).strip()
                drafted_next_steps_document_title = str(
                    drafted.get("next_steps_document_title") or ""
                ).strip()
                drafted_next_steps_document_concept = str(
                    drafted.get("next_steps_document_concept") or ""
                ).strip()
                drafted_next_steps_help_organization = str(
                    drafted.get("next_steps_help_organization") or ""
                ).strip()
                drafted_next_steps_help_url = str(
                    drafted.get("next_steps_help_url") or ""
                ).strip()
                drafted_next_steps_what_happens_next = str(
                    drafted.get("next_steps_what_happens_next") or ""
                ).strip()
                drafted_next_steps_what_can_decision_maker_do = str(
                    drafted.get("next_steps_what_can_decision_maker_do") or ""
                ).strip()
                drafted_next_steps_what_happens_if_i_win = str(
                    drafted.get("next_steps_what_happens_if_i_win") or ""
                ).strip()
                if drafted_landing_page_url and not is_url(drafted_landing_page_url):
                    drafted_landing_page_url = ""
                if drafted_next_steps_help_url and not is_url(
                    drafted_next_steps_help_url
                ):
                    drafted_next_steps_help_url = ""

                # Keep this aligned: next-steps "what happens next" should mirror
                # "when you are finished" unless the model omitted one of them.
                if drafted_when_finished and not drafted_next_steps_what_happens_next:
                    drafted_next_steps_what_happens_next = drafted_when_finished
                elif drafted_next_steps_what_happens_next and not drafted_when_finished:
                    drafted_when_finished = drafted_next_steps_what_happens_next
                elif drafted_when_finished and drafted_next_steps_what_happens_next:
                    drafted_next_steps_what_happens_next = drafted_when_finished
                if drafted_title:
                    # Only a candidate: see choose_title()
                    self.llm_draft_title = drafted_title
                if apply:
                    if intro_prompt:
                        self.intro_prompt = intro_prompt
                    if drafted_description:
                        self.description = drafted_description
                    if drafted_can_use:
                        self.can_I_use_this_form = drafted_can_use
                    if drafted_getting_started:
                        self.getting_started = drafted_getting_started
                    if drafted_when_finished:
                        self.when_you_are_finished = drafted_when_finished
                    if drafted_landing_page_url:
                        self.landing_page_url = drafted_landing_page_url
                    if drafted_next_steps_document_title:
                        self.next_steps_document_title = (
                            drafted_next_steps_document_title
                        )
                    if drafted_next_steps_document_concept:
                        self.next_steps_document_concept = (
                            drafted_next_steps_document_concept
                        )
                    if drafted_next_steps_help_organization:
                        self.next_steps_help_organization = (
                            drafted_next_steps_help_organization
                        )
                    if drafted_next_steps_help_url:
                        self.next_steps_help_url = drafted_next_steps_help_url
                    if not hasattr(self, "custom_next_steps_instructions"):
                        self.custom_next_steps_instructions = {}
                    if drafted_next_steps_what_happens_next:
                        self.custom_next_steps_instructions["what_happens_next"] = (
                            drafted_next_steps_what_happens_next
                        )
                    if drafted_next_steps_what_can_decision_maker_do:
                        self.custom_next_steps_instructions[
                            "what_can_decision_maker_do"
                        ] = drafted_next_steps_what_can_decision_maker_do
                    if drafted_next_steps_what_happens_if_i_win:
                        self.custom_next_steps_instructions["what_happens_if_i_win"] = (
                            drafted_next_steps_what_happens_if_i_win
                        )
                else:
                    if intro_prompt:
                        self.llm_draft_intro_prompt = intro_prompt
                    if drafted_description:
                        self.llm_draft_description = drafted_description
                    if drafted_can_use:
                        self.llm_draft_can_i_use_this_form = drafted_can_use
                    if drafted_getting_started:
                        self.llm_draft_getting_started = drafted_getting_started
                    if drafted_when_finished:
                        self.llm_draft_when_you_are_finished = drafted_when_finished
                    if drafted_landing_page_url:
                        self.llm_draft_landing_page_url = drafted_landing_page_url
                    if drafted_next_steps_document_title:
                        self.llm_draft_next_steps_document_title = (
                            drafted_next_steps_document_title
                        )
                    if drafted_next_steps_document_concept:
                        self.llm_draft_next_steps_document_concept = (
                            drafted_next_steps_document_concept
                        )
                    if drafted_next_steps_help_organization:
                        self.llm_draft_next_steps_help_organization = (
                            drafted_next_steps_help_organization
                        )
                    if drafted_next_steps_help_url:
                        self.llm_draft_next_steps_help_url = drafted_next_steps_help_url
                    if drafted_next_steps_what_happens_next:
                        self.llm_draft_next_steps_what_happens_next = (
                            drafted_next_steps_what_happens_next
                        )
                    if drafted_next_steps_what_can_decision_maker_do:
                        self.llm_draft_next_steps_what_can_decision_maker_do = (
                            drafted_next_steps_what_can_decision_maker_do
                        )
                    if drafted_next_steps_what_happens_if_i_win:
                        self.llm_draft_next_steps_what_happens_if_i_win = (
                            drafted_next_steps_what_happens_if_i_win
                        )
                # The user reads these passages too, so they get the same
                # plain-language check as labels and screens
                reader_texts = [
                    ("title", drafted_title),
                    ("intro_prompt", intro_prompt),
                    ("description", drafted_description),
                    ("can_I_use_this_form", drafted_can_use),
                    ("getting_started", drafted_getting_started),
                    ("when_you_are_finished", drafted_when_finished),
                    ("what_happens_next", drafted_next_steps_what_happens_next),
                    (
                        "what_can_decision_maker_do",
                        drafted_next_steps_what_can_decision_maker_do,
                    ),
                    ("what_happens_if_i_win", drafted_next_steps_what_happens_if_i_win),
                ]
                self._reword_plainly_soon(
                    self._drafted_metadata_slot(name, apply)
                    for name, text in reader_texts
                    if text
                )

            if form_type in {
                "starts_case",
                "existing_case",
                "appeal",
                "letter",
                "other_form",
                "other",
            }:
                if apply:
                    self.form_type = form_type
                    self.court_related = self.form_type in {
                        "starts_case",
                        "existing_case",
                        "appeal",
                    }
                else:
                    self.llm_draft_form_type = form_type
                    self.llm_draft_court_related = form_type in {
                        "starts_case",
                        "existing_case",
                        "appeal",
                    }
            if role in {"plaintiff", "defendant", "unknown"}:
                if apply:
                    self.typical_role = role
                else:
                    self.llm_draft_typical_role = role
            log("LLM metadata prefill completed successfully", "info")
            return True
        except Exception as exc:
            log(f"LLM metadata prefill failed: {exc!r}")
            return False

    def llm_predict_state(self, apply: bool = True) -> bool:
        llms = _load_llms_module()
        if not llms:
            return False
        context_text = self._llm_context_text(max_chars=8000)
        if not context_text:
            return False

        try:
            us_subdivisions = pycountry.subdivisions.get(country_code="US") or []
            choices = {
                subdivision.code.split("-")[1]: subdivision.name
                for subdivision in us_subdivisions
                if subdivision.code.startswith("US-")
            }
            if not choices:
                return False
            predicted_state = _classify(
                llms,
                text=f"Title: {self.title}\nJurisdiction: {getattr(self, 'jurisdiction', '')}\n\n{context_text}",
                choices=choices,
                default_response=(getattr(self, "state", "") or "MA"),
                model=self._llm_default_model(),
            ).upper()
            if predicted_state not in choices:
                return False
            if apply:
                self.default_country_code = "US"
                self.state = predicted_state
                self.jurisdiction = "NAM-US-US+" + predicted_state
            else:
                self.llm_draft_default_country_code = "US"
                self.llm_draft_state = predicted_state
                self.llm_draft_jurisdiction = "NAM-US-US+" + predicted_state
            return True
        except Exception as exc:
            log(f"LLM state prediction failed: {exc!r}")
            return False

    def llm_refine_field_labels(
        self, apply: bool = True
    ) -> Union[int, Dict[str, Dict[str, str]]]:
        llms = _load_llms_module()
        if not llms:
            return 0

        custom_fields = [
            field
            for field in self.all_fields.custom()
            if not (
                hasattr(field, "field_type")
                and field.field_type in ["code", "skip this field"]
            )
        ]
        if not custom_fields:
            return 0

        context_text = self._llm_context_text(max_chars=12000)
        if not context_text:
            return 0

        try:
            field_payload = {
                field.variable: {
                    "current_label": (
                        field.label
                        if hasattr(field, "label")
                        else field.variable_name_guess
                    ),
                    "datatype": getattr(
                        field, "field_type", getattr(field, "field_type_guess", "text")
                    ),
                }
                for field in custom_fields
            }
            prompt = _prompt_str(
                "label_datatype_refinement_system_prompt",
                """
Rewrite each field label and suggest datatype.
Rules:
- keep legal meaning from context
- max 45 characters
- sentence fragment, not a sentence
- no variable names or underscores
- keep each key exactly the same
Return JSON object with shape:
{
  "field_variable": {
    "label": "Improved label",
    "datatype": "text"
  }
}
""".strip(),
            )
            response = llms.chat_completion(
                system_message=prompt,
                user_message="Context:\n"
                + context_text
                + "\n\nFields:\n"
                + json.dumps(field_payload),
                json_mode=True,
                model=self._llm_default_model(),
            )
            if not isinstance(response, dict):
                return {} if not apply else 0

            updates = _field_updates_from_llm_response(response, custom_fields)
            self._reword_plainly_soon((update, "label") for update in updates.values())
            if not apply:
                return updates

            self.apply_llm_field_updates(updates)
            return len(updates)
        except Exception as exc:
            log(f"LLM field-label refinement failed: {exc!r}")
            return {} if not apply else 0

    def ask_for_structure(self) -> Optional["_StructureRequest"]:
        """Start asking the model for structure proposals, in the background.

        The question only needs the form's text and fields, so drafting the
        metadata doesn't have to wait for this slower model. Pass the result
        to :meth:`llm_propose_structure`.

        Returns:
            Optional[_StructureRequest]: the request, or None if there is
            nothing to ask about.
        """
        llms = _load_llms_module()
        if not llms:
            return None
        context_text = self._llm_context_text(max_chars=14000)
        if not context_text:
            return None
        fields, rows = self._structure_field_inventory()
        if not rows:
            return None
        response = _background_calls().submit(
            # Carries docassemble's per-request context into the worker
            contextvars.copy_context().run,
            llms.chat_completion,
            system_message=_prompt_str("structure_system_prompt", STRUCTURE_PROMPT),
            user_message="Form text:\n"
            + context_text
            + "\n\nFields:\n"
            + json.dumps(rows, indent=0),
            json_mode=True,
            model=self._llm_structure_model(),
            # ALToolbox only knows o1/o3/gpt-5 reject a temperature; newer
            # models such as gpt-6-luna accept only the default of 1
            temperature=1,
        )
        return _StructureRequest(response, context_text, fields)

    def llm_propose_structure(
        self,
        apply: bool = True,
        regroup: bool = True,
        request: Optional["_StructureRequest"] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Ask the model for structural changes and apply the ones that check out.

        See :mod:`.llm_structure`. Each applied change is listed in the
        generation notes with the text from the form that supports it.

        Args:
            apply (bool): whether to change the interview's fields.
            regroup (bool): whether to redo the screens afterwards, which the
                caller turns off when the author supplied the screens.
            request (Optional[_StructureRequest]): a question already started
                with :meth:`ask_for_structure`; otherwise it is asked now.

        Returns:
            Dict[str, List[Dict[str, Any]]]: the accepted proposals.
        """
        empty: Dict[str, List[Dict[str, Any]]] = {}
        request = request or self.ask_for_structure()
        if request is None:
            return empty
        context_text, fields = request.context_text, request.fields
        try:
            response = request.response.result()
        except Exception as exc:
            log(f"LLM structure proposals failed: {exc!r}")
            return empty

        def label_maps_to(label: str) -> Optional[str]:
            settable = varname(str(label))
            try:
                target = map_raw_to_final_display(
                    settable,
                    custom_people_plurals_map=self.all_fields.custom_people_plurals,
                )
            except ParsingException:
                return None
            return target if target and target != settable else None

        proposals = validated_proposals(response, context_text, fields, label_maps_to)
        if apply:
            self.apply_structure_proposals(proposals, regroup=regroup)
        return proposals

    def _structure_field_inventory(
        self,
    ) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        """The fields the model may name, for checking and for the prompt."""
        fields: Dict[str, Dict[str, Any]] = {}
        rows: List[Dict[str, Any]] = []
        for field in self.all_fields.custom():
            field_type = _current_field_type(field)
            if field_type in ("code", "skip this field"):
                continue
            info: Dict[str, Any] = {
                "type": field_type,
                "pdf": getattr(field, "source_document_type", "") == "pdf"
                and field.final_display_var == field.variable
                and not field.is_option_group(),
            }
            row: Dict[str, Any] = {
                "field": field.variable,
                "label": (
                    field.label
                    if hasattr(field, "label")
                    else getattr(field, "variable_name_guess", field.variable)
                ),
                "type": field_type,
            }
            if field.is_option_group():
                info["choices"] = [str(o) for o in getattr(field, "choice_options", [])]
                row["choices"] = info["choices"]
            fields[field.variable] = info
            rows.append(row)
        return fields, rows

    def apply_structure_proposals(
        self, proposals: Optional[Mapping[str, Any]], regroup: bool = True
    ) -> None:
        """Apply checked structure proposals; see :meth:`llm_propose_structure`."""
        if not proposals:
            return
        all_fields = self.all_fields
        by_variable = {field.variable: field for field in all_fields.elements}
        changed_fields = False

        for remap in proposals.get("remaps") or []:
            field = by_variable.get(remap["field"])
            if field is None:
                continue
            field.variable = varname(remap["label"])
            field.final_display_var = remap["target"]
            field.group = DAFieldGroup.BUILT_IN
            field.label = field.variable_name_guess
            changed_fields = True
            all_fields.add_generation_note(
                f"AI: {remap['field']} is now {remap['target']} "
                f"(the form says \u201c{remap['evidence']}\u201d)."
            )

        to_remove: List[int] = []
        for group in proposals.get("choice_groups") or []:
            if "fields" not in group:
                field = by_variable.get(group["field"])
                if field is not None and field.is_option_group():
                    field.field_type_guess = "multiple choice radio"
                    if hasattr(field, "field_type"):
                        field.field_type = "multiple choice radio"
                    all_fields.add_generation_note(
                        f"AI: only one of {group['field']} may be chosen, so it "
                        f"is radio buttons (the form says \u201c{group['evidence']}\u201d)."
                    )
                continue
            members = [
                by_variable[name] for name in group["fields"] if name in by_variable
            ]
            if len(members) != len(group["fields"]):
                continue
            prefix = os.path.commonprefix([member.variable for member in members])
            prefix = prefix[: prefix.rfind("_") + 1] if "_" in prefix else ""
            options = [
                member.variable[len(prefix) :] or member.variable for member in members
            ]
            field_type = (
                "multiple choice radio"
                if group["kind"] == "radio"
                else "multiple choice checkboxes"
            )
            to_remove += all_fields._merge_into_choice(
                members, group["variable"], options, field_type
            )
            changed_fields = True
            all_fields.add_generation_note(
                f"AI: {', '.join(group['fields'])} are one question, "
                f"{group['variable']} (the form says \u201c{group['evidence']}\u201d)."
            )
        if to_remove:
            all_fields.delitem(*sorted(set(to_remove)))
        if changed_fields:
            all_fields.consolidate_duplicate_fields("pdf")
            by_variable = {field.variable: field for field in all_fields.elements}

        for condition in proposals.get("conditions") or []:
            field, control = by_variable.get(condition["field"]), by_variable.get(
                condition["when"]
            )
            if field is None or control is None:
                continue
            choice = condition.get("choice")
            field.show_if, field.shown_when = _show_if_condition(
                control.final_display_var, _current_field_type(control), choice
            )
            field.shown_after = control.variable
            all_fields.add_generation_note(
                f"AI: {condition['field']} is only asked after {condition['when']}"
                f"{' is ' + choice if choice else ''} (the form says "
                f"\u201c{condition['evidence']}\u201d)."
            )

        if regroup and changed_fields and hasattr(self, "questions"):
            self.questions.clear()
            self.auto_group_fields()

    def llm_group_fields(self, apply: bool = True) -> Union[bool, List[Screen]]:
        llms = _load_llms_module()
        if not llms:
            return False

        custom_fields = [
            field
            for field in self.all_fields.custom()
            if not (
                hasattr(field, "field_type")
                and field.field_type in ["code", "skip this field"]
            )
        ]
        if not custom_fields:
            return False

        try:
            context_text = self._llm_context_text(max_chars=10000)
            field_rows = [
                {
                    "field": field.variable,
                    "label": (
                        field.label
                        if hasattr(field, "label")
                        else field.variable_name_guess
                    ),
                }
                for field in custom_fields
            ]
            prompt = _prompt_str(
                "grouping_system_prompt",
                """
Group fields into interview screens.
Return JSON object with this key:
- screens: list of objects, each with:
  - question (short screen title)
  - subquestion (optional short helper text)
  - fields (list of field variable names)

Rules:
- Use each field at most once
- Prefer 2-8 fields per screen
- Keep related fields together
""".strip(),
            )
            response = llms.chat_completion(
                system_message=prompt,
                user_message="Context:\n"
                + context_text
                + "\n\nFields:\n"
                + json.dumps(field_rows),
                json_mode=True,
                model=self._llm_default_model(),
            )
            if not isinstance(response, dict) or not isinstance(
                response.get("screens"), list
            ):
                return [] if not apply else False

            by_variable = {field.variable: field for field in custom_fields}
            used: Set[str] = set()
            screen_list: List[Screen] = []
            for raw_screen in response.get("screens", []):
                if not isinstance(raw_screen, dict):
                    continue
                fields = raw_screen.get("fields")
                if not isinstance(fields, list):
                    continue
                field_defs: List[FieldDefinition] = []
                for variable in fields:
                    if (
                        not isinstance(variable, str)
                        or variable not in by_variable
                        or variable in used
                    ):
                        continue
                    used.add(variable)
                    field_defs.append(_grouped_field_definition(by_variable[variable]))
                if field_defs:
                    subquestion = str(raw_screen.get("subquestion") or "")
                    screen_list.append(
                        {
                            "question": str(
                                raw_screen.get("question") or "More information"
                            ),
                            # "Type your contact information below" adds reading,
                            # not help
                            "subquestion": (
                                ""
                                if is_filler_subquestion(subquestion)
                                else subquestion
                            ),
                            "fields": field_defs,
                        }
                    )
            self._reword_plainly_soon(
                (screen, key)
                for screen in screen_list
                for key in ("question", "subquestion")
            )

            for field in custom_fields:
                if field.variable in used:
                    continue
                screen_list.append(
                    {
                        "question": (
                            field.label
                            if hasattr(field, "label")
                            else field.variable_name_guess
                        ),
                        "subquestion": "",
                        "fields": [_grouped_field_definition(field)],
                    }
                )

            if not screen_list:
                return [] if not apply else False
            _place_detail_definitions_after_controls(
                screen_list,
                {
                    field.variable: field.shown_after
                    for field in custom_fields
                    if getattr(field, "shown_after", None)
                },
            )
            if not apply:
                return screen_list
            if hasattr(self, "questions"):
                try:
                    self.questions.clear()
                except Exception:
                    self.initializeAttribute("questions", DAQuestionList)
            else:
                self.initializeAttribute("questions", DAQuestionList)
            self.questions.gathered = False
            self.create_questions_from_screen_list(screen_list)
            return True
        except Exception as exc:
            log(f"LLM screen grouping failed: {exc!r}")
            return [] if not apply else False

    def apply_llm_field_updates(
        self, field_updates: Mapping[str, Mapping[str, Any]]
    ) -> int:
        if not field_updates:
            return 0
        by_variable = {field.variable: field for field in self.all_fields.custom()}
        updated = 0
        for variable, update in field_updates.items():
            if variable not in by_variable:
                continue
            field_obj = by_variable[variable]
            label = _safe_short_label(str(update.get("label", "")), 45)
            datatype = _normalize_field_type(str(update.get("datatype", "")))
            if label:
                field_obj.label = label
                field_obj.has_label = True
            if field_obj.is_option_group() or getattr(
                field_obj, "choices_from_template", False
            ):
                # Each choice is a box in the PDF, or a value the template
                # compares against; a model's rewording would unhook them
                if label:
                    updated += 1
                continue
            choices = update.get("choices")
            if datatype in CHOICE_FIELD_TYPES:
                if choices:
                    field_obj.choices = "\n".join(choices)
                elif not getattr(field_obj, "choices", ""):
                    # Never leave a choice question with nothing to choose
                    datatype = ""
            if datatype == "text" and _needs_room_to_answer(field_obj, label):
                # "Legal arguments" squeezed into one line was the model's
                # call; the name and the label both say it needs a text area
                datatype = "area"
            if datatype:
                field_obj.field_type = datatype
            if label or datatype:
                updated += 1
        return updated

    def _drafted_metadata_slot(self, name: str, apply: bool) -> Tuple[Any, str]:
        """Where :meth:`llm_prefill_metadata` keeps the passage it drafted."""
        if name == "title":
            return self, "llm_draft_title"
        if not apply:
            return self, _DRAFT_METADATA_ATTRIBUTES[name]
        if name in _NEXT_STEPS_PASSAGES:
            return self.custom_next_steps_instructions, name
        return self, name

    def _reword_plainly_soon(self, slots: Iterable[Tuple[Any, str]]) -> None:
        """Rewrite formal words in AI-written text; see :func:`_reword_plainly`.

        Inside :meth:`_plain_wording_in_one_call`, the text waits for that
        one model call, instead of a call per drafting stage.
        """
        pending = getattr(self, "_pending_plain_wording", None)
        if pending is None:
            _reword_plainly(slots, self._text_copies())
        else:
            pending.extend(slots)

    @contextmanager
    def _plain_wording_in_one_call(
        self, more_copies: Callable[[], Iterable[Tuple[Any, str]]] = lambda: ()
    ) -> Iterator[None]:
        """Make one plain-language rewrite for all the drafting stages inside.

        Args:
            more_copies: other places the drafted text was copied to.
        """
        if getattr(self, "_pending_plain_wording", None) is not None:
            yield
            return
        self._pending_plain_wording: List[Tuple[Any, str]] = []
        try:
            yield
        finally:
            slots = self._pending_plain_wording
            del self._pending_plain_wording
            _reword_plainly(slots, [*self._text_copies(), *more_copies()])

    def _text_copies(self) -> List[Tuple[Any, str]]:
        """Where drafted labels and screen text end up once applied."""
        fields = list(self.all_fields.elements)
        copies: List[Tuple[Any, str]] = []
        questions = getattr(self, "questions", None)
        for question in getattr(questions, "elements", []):
            copies += [(question, "question_text"), (question, "subquestion_text")]
            fields += getattr(getattr(question, "field_list", None), "elements", [])
        return copies + [(field, "label") for field in fields]

    def llm_generate_draft_payload(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        with self._plain_wording_in_one_call(
            lambda: [
                (definition, "label")
                for screen in payload.get("screen_list") or []
                for definition in screen.get("fields", [])
            ]
        ):
            self._draft_payload(payload)
        for key in [
            "llm_draft_title",
            "llm_draft_intro_prompt",
            "llm_draft_description",
            "llm_draft_can_i_use_this_form",
            "llm_draft_getting_started",
            "llm_draft_when_you_are_finished",
            "llm_draft_landing_page_url",
            "llm_draft_next_steps_document_title",
            "llm_draft_next_steps_document_concept",
            "llm_draft_next_steps_help_organization",
            "llm_draft_next_steps_help_url",
            "llm_draft_next_steps_what_happens_next",
            "llm_draft_next_steps_what_can_decision_maker_do",
            "llm_draft_next_steps_what_happens_if_i_win",
            "llm_draft_form_type",
            "llm_draft_court_related",
            "llm_draft_typical_role",
            "llm_draft_default_country_code",
            "llm_draft_state",
            "llm_draft_jurisdiction",
        ]:
            if hasattr(self, key):
                payload[key] = getattr(self, key)
        return payload

    def _draft_payload(self, payload: Dict[str, Any]) -> None:
        # Fetch reference site content upfront in background task
        self._prefetch_reference_site()
        structure_request = self.ask_for_structure()
        self.llm_prefill_metadata(apply=False)
        self.llm_predict_state(apply=False)
        # Restructure this copy first, so the screens below match the fields
        # the live interview will have once it applies the same proposals
        payload["structure_proposals"] = self.llm_propose_structure(
            apply=True, regroup=False, request=structure_request
        )
        field_updates = self.llm_refine_field_labels(apply=False)
        if not isinstance(field_updates, dict):
            field_updates = {}
        payload["field_updates"] = field_updates

        # Keep labels in grouped screen payload aligned with drafted updates.
        if field_updates:
            self.apply_llm_field_updates(field_updates)
        payload["screen_list"] = self.llm_group_fields(apply=False)

    def choose_title(self, typed_title: str = "", filename: str = "") -> None:
        """Name the interview from the best title it has.

        A title the author typed wins, then one AI drafting wrote from the
        form itself, then one made from the upload's filename. With none of
        them, the title auto assignment gave it stays.
        """
        drafted = _safe_short_label(str(getattr(self, "llm_draft_title", "")), 100)
        if str(typed_title or "").strip():
            _apply_title_to_interview(self, str(typed_title).strip())
        elif drafted:
            _apply_title_to_interview(self, drafted, short_title_length=25)
        elif filename:
            _apply_exact_name_to_interview(self, filename)

    def apply_llm_draft_payload(self, payload: Mapping[str, Any]) -> None:
        if not payload:
            return
        for key in [
            "llm_draft_title",
            "llm_draft_intro_prompt",
            "llm_draft_description",
            "llm_draft_can_i_use_this_form",
            "llm_draft_getting_started",
            "llm_draft_when_you_are_finished",
            "llm_draft_landing_page_url",
            "llm_draft_next_steps_document_title",
            "llm_draft_next_steps_document_concept",
            "llm_draft_next_steps_help_organization",
            "llm_draft_next_steps_help_url",
            "llm_draft_next_steps_what_happens_next",
            "llm_draft_next_steps_what_can_decision_maker_do",
            "llm_draft_next_steps_what_happens_if_i_win",
            "llm_draft_form_type",
            "llm_draft_court_related",
            "llm_draft_typical_role",
            "llm_draft_default_country_code",
            "llm_draft_state",
            "llm_draft_jurisdiction",
        ]:
            if key in payload:
                setattr(self, key, payload[key])

        # Apply drafted next-steps values to live fields so lucky mode can use them
        # even when skipping the step-by-step customization screen.
        if hasattr(self, "llm_draft_next_steps_document_title"):
            self.next_steps_document_title = self.llm_draft_next_steps_document_title
        if hasattr(self, "llm_draft_next_steps_document_concept"):
            self.next_steps_document_concept = (
                self.llm_draft_next_steps_document_concept
            )
        if hasattr(self, "llm_draft_next_steps_help_organization"):
            self.next_steps_help_organization = (
                self.llm_draft_next_steps_help_organization
            )
        if hasattr(self, "llm_draft_next_steps_help_url"):
            self.next_steps_help_url = self.llm_draft_next_steps_help_url
        if not hasattr(self, "custom_next_steps_instructions"):
            self.custom_next_steps_instructions = {}
        if hasattr(self, "llm_draft_next_steps_what_happens_next"):
            self.custom_next_steps_instructions["what_happens_next"] = (
                self.llm_draft_next_steps_what_happens_next
            )
        if hasattr(self, "llm_draft_next_steps_what_can_decision_maker_do"):
            self.custom_next_steps_instructions["what_can_decision_maker_do"] = (
                self.llm_draft_next_steps_what_can_decision_maker_do
            )
        if hasattr(self, "llm_draft_next_steps_what_happens_if_i_win"):
            self.custom_next_steps_instructions["what_happens_if_i_win"] = (
                self.llm_draft_next_steps_what_happens_if_i_win
            )

        # Lucky mode skips the step-by-step metadata screens, so copy drafted
        # intro metadata onto the live interview fields before rendering output.
        self.choose_title()
        if hasattr(self, "llm_draft_intro_prompt"):
            intro_prompt = _safe_short_label(str(self.llm_draft_intro_prompt), 60)
            if intro_prompt:
                self.intro_prompt = intro_prompt
        if hasattr(self, "llm_draft_description"):
            description = str(self.llm_draft_description or "").strip()
            if description:
                self.description = description
        if hasattr(self, "llm_draft_can_i_use_this_form"):
            can_use = str(self.llm_draft_can_i_use_this_form or "").strip()
            if can_use:
                self.can_I_use_this_form = can_use
        if hasattr(self, "llm_draft_getting_started"):
            getting_started = str(self.llm_draft_getting_started or "").strip()
            if getting_started:
                self.getting_started = getting_started
        if hasattr(self, "llm_draft_when_you_are_finished"):
            when_finished = str(self.llm_draft_when_you_are_finished or "").strip()
            if when_finished:
                self.when_you_are_finished = when_finished
        if hasattr(self, "llm_draft_landing_page_url"):
            landing_page_url = str(self.llm_draft_landing_page_url or "").strip()
            if landing_page_url and is_url(landing_page_url):
                self.landing_page_url = landing_page_url
        if hasattr(self, "llm_draft_typical_role"):
            role = str(self.llm_draft_typical_role)
            if role in {"plaintiff", "defendant"}:
                self.typical_role = role
        if hasattr(self, "llm_draft_form_type"):
            form_type = str(self.llm_draft_form_type)
            if form_type in {
                "starts_case",
                "existing_case",
                "appeal",
                "letter",
                "other_form",
                "other",
            }:
                self.form_type = form_type
                self.court_related = form_type in {
                    "starts_case",
                    "existing_case",
                    "appeal",
                }

        structure = payload.get("structure_proposals")
        if isinstance(structure, Mapping):
            # Same proposals the background copy applied before grouping, so
            # the screens below name fields this interview now has
            self.apply_structure_proposals(structure, regroup=False)

        field_updates = payload.get("field_updates")
        if isinstance(field_updates, Mapping):
            self.apply_llm_field_updates(field_updates)

        screen_list = payload.get("screen_list")
        if isinstance(screen_list, list) and screen_list:
            if isinstance(field_updates, Mapping) and field_updates:
                refreshed_screens: List[Screen] = []
                for raw_screen in screen_list:
                    if not isinstance(raw_screen, Mapping):
                        continue
                    rewritten_screen = dict(raw_screen)
                    fields = rewritten_screen.get("fields")
                    if isinstance(fields, list):
                        refreshed_fields: List[FieldDefinition] = []
                        for raw_field in fields:
                            if not isinstance(raw_field, Mapping):
                                continue
                            rewritten_field = dict(raw_field)
                            variable = rewritten_field.get("field")
                            update = (
                                field_updates.get(variable)
                                if isinstance(variable, str)
                                else None
                            )
                            if isinstance(update, Mapping):
                                label = _safe_short_label(
                                    str(update.get("label", "")), 45
                                )
                                datatype = _normalize_field_type(
                                    str(update.get("datatype", ""))
                                )
                                if label:
                                    rewritten_field["label"] = label
                                if datatype:
                                    rewritten_field["datatype"] = datatype
                            refreshed_fields.append(
                                cast(FieldDefinition, rewritten_field)
                            )
                        rewritten_screen["fields"] = refreshed_fields
                    refreshed_screens.append(cast(Screen, rewritten_screen))
                screen_list = refreshed_screens
            if hasattr(self, "questions"):
                try:
                    self.questions.clear()
                except Exception:
                    self.initializeAttribute("questions", DAQuestionList)
            else:
                self.initializeAttribute("questions", DAQuestionList)
            self.questions.gathered = False
            self.create_questions_from_screen_list(cast(List[Screen], screen_list))

    def _set_title(self, url=None, input_file=None):
        if url:
            draft_title = url
        elif input_file:
            # A multi-document interview is named after its first template: the
            # rest are companion forms filed alongside it.
            if isinstance(input_file, (list, tuple)):
                input_file = input_file[0]
            draft_title = getattr(input_file, "filename", None) or input_file.path()
        else:
            draft_title = self.uploaded_templates[0].filename
        return title_from_filename(draft_title)

    def _set_template_from_url(self, url: str):
        self.uploaded_templates = DAFileList(
            self.attr_name("uploaded_templates"), auto_gather=False, gathered=True
        )
        self.uploaded_templates[0] = DAFile(
            self.attr_name("uploaded_templates") + "[0]"
        )
        self.uploaded_templates[0].initialize(extension="pdf")
        self.uploaded_templates[0].from_url(url)
        self.uploaded_templates[0].created = True

    def _set_template_from_file(
        self,
        input_file: Union[
            DAFileList, DAFile, DAStaticFile, List[Union[DAFile, DAStaticFile]]
        ],
    ):
        if isinstance(input_file, DAFileList):
            self.uploaded_templates = input_file.copy_deep(
                self.attr_name("uploaded_templates")
            )
            self._rename_uploaded_templates_safely()
            return
        # A plain list is how the non-interview entry points hand us several
        # templates: they build the file objects themselves, so there is
        # nothing to copy away from a caller's variable.
        if isinstance(input_file, (list, tuple)):
            self.uploaded_templates = DAFileList(
                self.attr_name("uploaded_templates"), auto_gather=False, gathered=True
            )
            for index, one_file in enumerate(input_file):
                self.uploaded_templates[index] = one_file
            self._rename_uploaded_templates_safely()
            return
        self.uploaded_templates = DAFileList(
            self.attr_name("uploaded_templates"), auto_gather=False, gathered=True
        )
        self.uploaded_templates[0] = input_file.copy_deep(
            self.attr_name("uploaded_templates") + "[0]"
        )
        self._rename_uploaded_templates_safely()

    def _rename_uploaded_templates_safely(self) -> None:
        """Give every uploaded template a name Docassemble can resolve.

        Docassemble keeps accents and spaces in the name it gives an uploaded
        file, then strips both out again when it resolves a Playground
        `docx template file:` reference -- so the generated interview would
        report a template missing that is sitting in the project. The name on
        the file object is the one the YAML and the package both use, so it is
        the one to fix.

        Only real uploads are renamed. A `DAStaticFile`'s filename *is* how it
        finds itself on disk, and the callers that hand us those have already
        named them.
        """
        # Two names that differed only in punctuation -- `demand (1).docx` and
        # `demand 1.docx` -- would collide once both are made safe, and a
        # package cannot hold two templates under one name.
        used: Set[str] = {
            str(getattr(template, "filename", "") or "")
            for template in self.uploaded_templates
            if not isinstance(template, DAFile)
        }
        for template in self.uploaded_templates:
            if not isinstance(template, DAFile):
                continue
            current = str(getattr(template, "filename", "") or "")
            safe_name = safe_project_filename(current, default_stem="template")
            stem, extension = os.path.splitext(safe_name)
            counter = 1
            while safe_name in used:
                counter += 1
                safe_name = f"{stem}_{counter}{extension}"
            used.add(safe_name)
            if safe_name != current:
                template.filename = safe_name

    def _guess_posture(self, title: str):
        """
        Guess posture of the case using simple heuristics.
        """
        title = title.lower()

        starts_case_keywords = [
            "petition",
            "complaint",
            "initiation",
            "application",
            "claim",
            "suit",
            "filing",
        ]
        existing_case_keywords = [
            "motion",
            "response",
            "reply",
            "answer",
            "counterclaim",
            "rejoinder",
            "objection",
            "brief",
            "memorandum",
            "declaration",
            "affidavit",
        ]
        appeal_keywords = ["appeal", "appellate", "review", "reversal", "circuit"]
        letter_keywords = ["letter", "correspondence", "notice", "communication"]
        other_form_keywords = ["form", "certificate", "record"]

        if any(keyword in title for keyword in starts_case_keywords):
            return "starts_case"
        if any(keyword in title for keyword in existing_case_keywords):
            return "existing_case"
        if any(keyword in title for keyword in appeal_keywords):
            return "appeal"
        if any(keyword in title for keyword in letter_keywords):
            return "letter"
        if any(keyword in title for keyword in other_form_keywords):
            return "other_form"

        return "other"

    def _guess_intro_prompt(self, title: str):
        """Create a reasonable opening prompt for the form based on its title

        Args:
            title (str): The title of the form
        """

        if self.form_type == "starts_case":
            return "Ask the court for a " + title
        elif self.form_type == "existing_case":
            return "File a " + title
        elif self.form_type == "letter":
            return "Write a " + title
        return "Get a " + title

    def _guess_getting_started(self, title: str) -> str:
        """Create a form-specific non-LLM intro instead of a placeholder."""

        intro_prompt = getattr(self, "intro_prompt", "") or self._guess_intro_prompt(
            title
        )
        action = (
            intro_prompt[0:1].lower() + intro_prompt[1:]
            if intro_prompt
            else "complete this form"
        )
        title_text = str(title or "this form").strip() or "this form"
        role_text = (
            "your court case"
            if getattr(self, "court_related", True)
            else "your request"
        )
        completion_text = (
            "When you are finished, you can review your answers and download your completed form."
            if getattr(self, "include_download_screen", True)
            else "When you are finished, you can review and submit your answers. A copy of your answers will be saved."
        )
        return (
            f"This interview will help you {action}.\n\n"
            "Before you get started, gather any information you have about:\n\n"
            f"1. The people or organizations named in the {title_text}.\n"
            f"1. Important dates, addresses, and contact information for {role_text}.\n"
            "1. Any papers, notices, or records that you may need to refer to.\n\n"
            + completion_text
        )

    def default_can_I_use_this_form(self) -> str:
        """A plain first draft of who the form is for, from its title and type.

        Only the publishing metadata uses it, when nothing better was written;
        the intro screen already says what the interview helps with.
        """
        title_text = str(getattr(self, "title", "") or "").strip() or "this form"
        form_type = getattr(self, "form_type", "other")
        if form_type == "letter":
            return f"Use this interview if you need to write the {title_text}."
        if form_type in ("starts_case", "existing_case", "appeal"):
            return (
                f"Use this interview if you need to file the {title_text} "
                "in your court case."
            )
        return f"Use this interview if you need to fill out the {title_text}."

    def _guess_role(self, title: str):
        """Guess role from the form's title, using some simple heuristics.

        Args:
            title (str): The title of the form
        """
        title = title.lower()

        defendant_keywords = [
            "answer",
            "defendant",
            "respondent",
            "rebuttal",
            "counterclaim",
            "objection",
        ]
        plaintiff_keywords = [
            "complaint",
            "petition",
            "plaintiff",
            "probate",
            "guardian",
            "application",
            "appeal",
            "claim",
            "suit",
            "action",
        ]

        if any(keyword in title for keyword in defendant_keywords):
            return "defendant"
        if any(keyword in title for keyword in plaintiff_keywords):
            return "plaintiff"

        return "unknown"

    def _guess_categories(self, title) -> List[str]:
        """
        Use the SPOT API to predict the form's categories. If SPOT is not available,
        use basic heuristics applied on the title.

        Returns:
            List[str]: A list of categories
        """
        # Get the full text of all templates
        full_text = ""
        for template in self.uploaded_templates:
            if template.filename.lower().endswith(".pdf"):
                full_text += pdf_text(template.path())
            elif template.filename.lower().endswith(".docx"):
                docx_data = docx2python(
                    template.path()
                )  # Will error with invalid value
                full_text += docx_data.text
        categories = formfyxer.spot(
            title + ": " + full_text,
            token=get_config("assembly line", {}).get("spot api key", None),
        )
        if categories and not "401" in categories:
            return categories
        # Top hits: Housing, Family, Consumer, Probate, Criminal, Traffic, Consumer, Health, Immigration, Employment
        if any(
            keyword in title.lower()
            for keyword in [
                "eviction",
                "foreclosure",
                "housing",
                "landlord",
                "tenant",
                "rent",
                "lease",
                "housing court",
                "unlawful detainer",
                "holdover",
                "evict",
            ]
        ):
            return ["HO-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "divorce",
                "custody",
                "child",
                "family",
                "marriage",
                "marital",
                "parent",
                "guardian",
                "adoption",
            ]
        ):
            return ["FA-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "consumer",
                "debt",
                "credit",
                "loan",
                "bankruptcy",
                "small claims",
            ]
        ):
            return ["MO-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "probate",
                "estate",
                "will",
                "trust",
                "inheritance",
                "executor",
                "administrator",
                "personal representative",
                "guardian",
                "conservator",
                "power of attorney",
            ]
        ):
            return ["ES-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in ["criminal", "crime", "misdemeanor", "felony"]
        ):
            return ["CR-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "traffic",
                "ticket",
                "speeding",
                "speed",
                "driving",
                "license",
                "suspension",
                "revocation",
                "revoked",
                "suspended",
                "violation",
                "violate",
                "infraction",
                "fine",
                "fee",
                "court costs",
                "court fee",
                "court fine",
            ]
        ):
            return ["TR-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "disability",
                "health",
                "medical",
                "medicaid",
                "medicare",
                "insurance",
                "benefits",
                "benefit",
                "social security",
                "ssi",
                "ssdi",
                "disability insurance",
                "disability benefits",
                "disability insurance benefits",
                "disability insurance benefit",
                "ssi",
                "social security",
            ]
        ):
            return ["HE-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "visa",
                "asylum",
                "refugee",
                "naturalization",
                "citizenship",
                "alien",
                "deportation",
                "adjustment of status",
                "i-130",
                "n-400",
                "immigration",
                "immigrant",
            ]
        ):
            return ["IM-00-00-00-00"]
        elif any(
            keyword in title.lower()
            for keyword in [
                "employment",
                "unemployment",
                "insurance",
                "claim",
                "benefit",
                "wage",
                "jobless",
                "compensation",
                "workforce",
                "layoff",
            ]
        ):
            return ["WO-00-00-00-00"]
        return []

    def _null_group_fields(self):
        return {"Screen 1": [field.variable for field in self.all_fields.custom()]}

    def create_questions_from_screen_list(self, screen_list: List[Screen]):
        """
        Create a question for each screen in the screen list. This is an alternative to
        allow an author to upload a list of fields and then create a question for each
        without using FormFyxer's auto field creation.

        Args:
            screen_list (list): A list of dictionaries, each representing a screen
        """
        self.questions.auto_gather = False
        for screen in screen_list:
            if not (screen.get("question") or "").strip():
                continue
            new_screen = self.questions.appendObject()
            continue_button_field = _get_continue_button_field(screen)
            if continue_button_field:
                new_screen.continue_button_field = continue_button_field
                new_screen.is_informational = True
                new_screen.needs_continue_button_field = True
            else:
                new_screen.is_informational = False
                new_screen.needs_continue_button_field = False
            new_screen.type = "question"
            new_screen.question_text = screen.get("question", "")
            new_screen.subquestion_text = screen.get("subquestion", "")
            for field in screen.get("fields", []) or []:
                field_type = _field_type_from_definition(field)
                if field_type in ["skip this field", "code"]:
                    continue
                new_field = new_screen.field_list.appendObject()

                if field.get("label") and field.get("field"):
                    new_field.variable = field.get("field")
                    new_field.label = field.get("label")
                else:
                    first_item = next(iter(field.items()))
                    new_field.variable = first_item[1]
                    new_field.label = first_item[0]
                # Keep screen-list-created fields consistent with DAField objects
                # produced by template scanning and manual field editing.
                new_field.has_label = True
                new_field.final_display_var = new_field.variable
                new_field.source_document_type = "docx"
                # For some reason we made the field_type not exactly the same as the datatype in Docassemble
                # TODO: consider refactoring this
                if field_type:
                    new_field.field_type = field_type
                else:
                    new_field.field_type = "text"
                if field.get("maxlength"):
                    new_field.maxlength = field.get("maxlength", None)
                if field.get("choices"):
                    # We turn choices into a newline separated string
                    new_field.choices = "\n".join(field.get("choices") or [])
                if field.get("default") is not None:
                    new_field.default = field.get("default")
                if field.get("min"):
                    new_field.range_min = field.get("min", None)
                if field.get("max"):
                    new_field.range_max = field.get("max", None)
                if field.get("step"):
                    new_field.range_step = field.get("step", None)
                if field.get("required") == False:
                    new_field.is_optional = True
                if field.get("show if"):
                    new_field.show_if = field.get("show if")
            new_screen.field_list.gathered = True
            if not screen.get("fields"):
                new_screen.needs_continue_button_field = True
        self.questions.gathered = True

    def auto_group_fields(self):
        """Put the custom fields on screens, without calling a language model.

        Generation with AI assist off makes no model calls; the AI path regroups
        with :meth:`llm_group_fields` instead. See :mod:`.field_grouping`.
        """
        custom_fields = list(self.all_fields.custom())
        labels = {
            field.variable: str(
                getattr(field, "label", "") or field.variable_name_guess
            )
            for field in custom_fields
        }
        field_grouping = unique_titles(
            group_fields_into_screens(
                [field.variable for field in custom_fields],
                label_for=lambda variable: labels.get(variable, variable),
            )
        )
        _place_details_after_controls(
            field_grouping,
            {
                field.variable: field.shown_after
                for field in custom_fields
                if getattr(field, "shown_after", None)
            },
        )
        self.field_grouping = field_grouping
        self.questions.auto_gather = False
        by_variable: Dict[str, DAField] = {}
        for field in self.all_fields:
            by_variable.setdefault(field.variable, field)
        for title, group_fields in field_grouping.items():
            new_screen = self.questions.appendObject()
            new_screen.is_informational_screen = False
            new_screen.has_mandatory_field = True
            new_screen.type = "question"
            new_screen.needs_continue_button_field = False
            new_screen.question_text = title
            new_screen.subquestion_text = ""
            new_screen.field_list.clear()
            for variable in group_fields:
                new_screen.field_list.append(by_variable[variable])
            new_screen.field_list.gathered = True
            if not new_screen.field_list:
                new_screen.needs_continue_button_field = True
        self.questions.gathered = True

    def _auto_load_fields(self):
        """
        Automatically scan the interview's templates for fields and process
        them.
        """
        self.all_fields.clear()
        self.all_fields.docx_loop_attributes = {}
        self.all_fields.add_fields_from_file(self.uploaded_templates)
        self.all_fields.gathered = True

    def get_file_types(self) -> Literal["pdf", "docx", "mixed"]:
        """
        Return the type of templates this interview assembles
        """
        kinds = set()
        for f in self.uploaded_templates:
            if f.filename.lower().endswith(".pdf"):
                if "docx" in kinds:
                    return "mixed"
                kinds.add("pdf")
            elif f.filename.lower().endswith(".docx"):
                if "pdf" in kinds:
                    return "mixed"
                kinds.add("docx")
        if len(kinds) == 1:
            if "pdf" in kinds:
                return "pdf"
            return "docx"
        return "mixed"

    def has_all_unlabeled_pdfs(self) -> bool:
        """
        Returns true only if the uploaded templates are:
         1. all PDFs
         2. without form fields.
        """
        if self.get_file_types() in ["docx", "mixed"]:
            return False

        return not any(has_fields(f.path()) for f in self.uploaded_templates)


def fix_id(string: str) -> str:
    """Returns a valid, readable docassemble YAML block id"""
    if string and isinstance(string, str):
        return re.sub(r"[\W_]+", " ", string).strip()
    else:
        return str(uuid.uuid4())


def fix_variable_name(match) -> str:
    var_name = match.group(1)
    var_name = end_spaces.sub(r"", var_name)
    var_name = spaces.sub(r"_", var_name)
    var_name = invalid_var_characters.sub(r"", var_name)
    var_name = digit_start.sub(r"", var_name)
    if len(var_name):
        return r"${ " + var_name + " }"
    return r""


def indent_by(text: str, num: int) -> str:
    if not text:
        return ""
    return (" " * num) + re.sub(r"\r*\n", "\n" + (" " * num), text).rstrip() + "\n"


def oneline(text: str) -> str:
    """Replaces all new line characters with a space"""
    if text:
        return newlines.sub(r" ", text)
    return ""


def escape_quotes(text: str) -> str:
    """Escape both single and double quotes in strings"""
    return text.replace('"', '\\"').replace("'", "\\'")


def escape_double_quoted_yaml(text: str) -> str:
    """Escape only double quotes in a string and the escape character itself"""
    return text.replace("\\", r"\\").replace('"', r"\"")


def to_yaml_file(text: str) -> str:
    text = varname(text)
    text = re.sub(r"\..*", r"", text)
    text = re.sub(r"[^A-Za-z0-9]+", r"_", text)
    return text + ".yml"


def base_name(filename: str) -> str:
    return os.path.splitext(filename)[0]


def repr_str(text: str) -> str:
    return remove_u.sub(r"", repr(text))


def docx_variable_fix(variable: str) -> str:
    variable = re.sub(r"\\", "", variable)
    variable = re.sub(r"^([A-Za-z\_][A-Za-z\_0-9]*).*", r"\1", variable)
    return variable


def get_fields(document: Union[DAFile, DAFileList]) -> Iterable:
    """Get the list of fields needed inside a template file (PDF or Docx Jinja
    tags). This will include attributes referenced. Assumes a file that
    has a valid and exiting filepath."""
    # TODO(qs): refactor to use DAField object at this stage
    if isinstance(document, DAFileList):
        if document[0].mimetype == "application/pdf":
            return document[0].get_pdf_fields()
    else:
        if document.mimetype == "application/pdf":
            return document.get_pdf_fields()

    return get_docx_variables(docx_template_text(document.path()))


def get_question_file_variables(screens: List[Screen]) -> List[str]:
    """Extract the fields from a list of screens representing a Docassemble interview,
    such as might be supplied as an input to the Weaver in JSON format.

    Args:
        screens (List[Screen]): A list of screens, each represented as a dictionary

    Returns:
        List[str]: A list of variables
    """
    fields: List[str] = []
    for screen in screens:
        continue_button_field = _get_continue_button_field(screen)
        if continue_button_field:
            fields.append(continue_button_field)
        if screen.get("fields"):
            for field in screen.get("fields", []) or []:
                raw_field = field.get("field")
                if isinstance(raw_field, str) and raw_field:
                    fields.append(raw_field)
                else:
                    # Append the first value in the field dictionary, which is the variable name
                    fld_tmp = next(iter(field.values()))
                    if isinstance(fld_tmp, str):
                        fields.append(fld_tmp)
    # remove duplicates without changing order
    return list(dict.fromkeys(fields))


# A Jinja statement tag, with the whole inside captured. docxtpl adds `p`, `r`,
# `tr` and `tc` prefixes, and Jinja itself allows `-`/`+` whitespace control on
# either end, so the modifiers are stripped from the captured text separately.
JINJA_STATEMENT_TAG = re.compile(r"\{%(.*?)%\}", re.DOTALL)
JINJA_STATEMENT_PREFIX = re.compile(r"^(?:tr|tc|p|r)?[+\-]?\s*")
JINJA_STATEMENT_SUFFIX = re.compile(r"\s*[+\-]?$")
JINJA_FOR_STATEMENT = re.compile(r"^for\s+(.+?)\s+in\s+(.+)$", re.DOTALL)
JINJA_CONDITIONAL_STATEMENT = re.compile(r"^(?:el)?if\s+(.+)$", re.DOTALL)
# Either kind of Jinja tag, in the order they appear, so `for` blocks can be tracked
JINJA_ANY_TAG = re.compile(r"\{\{(.*?)\}\}|\{%(.*?)%\}", re.DOTALL)
JINJA_SIMPLE_OUTPUT = re.compile(r"^ *([^\} ]+) *$")
# A chain we can safely index into, i.e. `mylist` or `user.children`
JINJA_INDEXABLE_CHAIN = re.compile(r"^[A-Za-z_]\w*(?:\[[^\[\]]*\]|\.[A-Za-z_]\w*)*$")
# A string literal; Word's curly quotes were straightened by docx_template_text()
JINJA_STRING_LITERAL = re.compile(r"'[^']*'|\"[^\"]*\"")
# A string-literal subscript, i.e. the `["Address Line 1"]` in a dictionary lookup
JINJA_LITERAL_SUBSCRIPT = re.compile(r"\[\s*('[^']*'|\"[^\"]*\")\s*\]")
JINJA_KEY_PLACEHOLDER = re.compile(r"__alweaver_key_(\d+)__")


def _normalize_literal_subscripts(chain: str) -> str:
    """Rewrite string-literal subscripts the way Docassemble names them.

    A missing dictionary key raises an error naming the variable with the key's
    `repr()`, so `x["Zip"]` and `x['Zip']` are both asked for as `x['Zip']`. The
    question that sets it has to use that exact spelling to be found.
    """
    return JINJA_LITERAL_SUBSCRIPT.sub(
        lambda match: "[" + repr(match.group(1)[1:-1]) + "]", chain
    )


# A dotted/subscripted chain like `users[0].name.first` or `child.name.full()`
JINJA_VARIABLE_CHAIN = re.compile(
    r"[A-Za-z_]\w*(?:\[[^\[\]]*\]|\.[A-Za-z_]\w*(?:\(\s*\))?)*"
)
# Words that can start a chain but never name a variable we could gather. Jinja
# operators and literals, plus the built-in tests that follow `is`.
JINJA_NON_VARIABLE_WORDS = frozenset(
    {
        "and",
        "boolean",
        "callable",
        "defined",
        "divisibleby",
        "else",
        "eq",
        "escaped",
        "even",
        "false",
        "filter",
        "float",
        "ge",
        "gt",
        "in",
        "integer",
        "is",
        "iterable",
        "le",
        "loop",
        "lower",
        "lt",
        "mapping",
        "ne",
        "none",
        "not",
        "number",
        "odd",
        "or",
        "recursive",
        "sameas",
        "sequence",
        "string",
        "true",
        "undefined",
        "upper",
    }
)


def _variables_in_jinja_expression(expression: str) -> List[str]:
    """Pull everything that looks like a variable out of a Jinja expression.

    Unlike a simple "first word wins" match, this finds variables wherever they
    appear, so both sides of a comparison and both operands of `in` are picked
    up.

    Args:
        expression (str): the inside of a Jinja `if`/`elif` test or the iterable
            half of a `for` statement.

    Returns:
        List[str]: the variable chains found in the expression, in order.
    """
    # Dictionary keys belong to the variable, so set them aside before blanking
    # out the other string literals, whose contents must never be read as
    # variables. Blanking a key too would leave a `x[ ]` that isn't Python.
    keys: List[str] = []

    def set_key_aside(match: "re.Match[str]") -> str:
        keys.append(_normalize_literal_subscripts(match.group(0)))
        return f"[__alweaver_key_{len(keys) - 1}__]"

    expression = JINJA_LITERAL_SUBSCRIPT.sub(set_key_aside, expression)
    expression = JINJA_STRING_LITERAL.sub(" ", expression)
    found: Dict[str, None] = {}
    for match in JINJA_VARIABLE_CHAIN.finditer(expression):
        preceding = expression[: match.start()].rstrip()
        # `.attribute` and `|filter` continue the chain before them
        if preceding.endswith(".") or preceding.endswith("|"):
            continue
        # `some_function(x)` is a call, not something we can ask the user for
        if expression[match.end() :].lstrip().startswith("("):
            continue
        chain = match.group(0)
        root = re.split(r"[.\[]", chain, maxsplit=1)[0]
        if root in JINJA_NON_VARIABLE_WORDS or keyword.iskeyword(root):
            continue
        # Put the keys back, minus the brackets the placeholder already sits in
        found.setdefault(
            JINJA_KEY_PLACEHOLDER.sub(lambda key: keys[int(key.group(1))][1:-1], chain)
        )
    return list(found)


def _has_identifier_root(chain: str) -> bool:
    """True if the text up to the first `.` is a usable variable name.

    `users[0].name.first` qualifies; `currency(some_amount)` does not, because
    its root is a call rather than something the interview can assign to.
    """
    root = re.sub(r"\[.+\]", "", chain.split(".", 1)[0])
    return root.isidentifier()


def _resolve_loop_variable(
    chain: str, loop_scopes: Sequence[Dict[str, Optional[str]]]
) -> Optional[str]:
    """Rewrite a chain that starts with a `for` loop's target variable.

    A template that says `{% for item in mylist %}{{ item.attribute }}{% endfor %}`
    is not asking for a variable called `item` -- `item` only exists while the
    template renders. What the interview actually has to gather is
    `mylist[0].attribute`, so the loop target is swapped for an indexed
    reference to the thing being looped over.

    Args:
        chain (str): a variable chain found inside the loop body.
        loop_scopes (Sequence[Dict[str, Optional[str]]]): the enclosing `for`
            loops, outermost first. Each maps a loop target to the indexed
            replacement for it, or to None when there is nothing sensible to
            index (an unpacked tuple, or an iterable that is a whole expression).

    Returns:
        Optional[str]: the rewritten chain, or None if it should be dropped.
    """
    root = re.split(r"[.\[]", chain, maxsplit=1)[0]
    for scope in reversed(loop_scopes):
        for target, replacement in scope.items():
            subscript = re.search(r"\[\s*" + re.escape(target) + r"\s*\]", chain)
            if not subscript:
                continue
            # `selected[key]` inside `for key in selected` looks up each key of
            # the collection in turn; there is no one variable to ask for, and
            # the `for` statement already recorded the collection itself
            if replacement == chain[: subscript.start()] + "[0]":
                return None
            # Any other `users[i]` is a loop counter standing in for an index
            chain = chain[: subscript.start()] + "[0]" + chain[subscript.end() :]
    for scope in reversed(loop_scopes):
        if root not in scope:
            continue
        replacement = scope[root]
        remainder = chain[len(root) :]
        # A bare `{{ item }}` says nothing beyond what the iterable already told us
        if replacement is None or not remainder:
            return None
        return replacement + remainder
    return chain


def _loop_target_replacements(
    targets: str,
    iterable_expression: str,
    loop_scopes: Sequence[Dict[str, Optional[str]]],
) -> Dict[str, Optional[str]]:
    """Work out what each target of a `for` statement should be rewritten to."""
    names = [name.strip() for name in targets.split(",")]
    if len(names) != 1 or not names[0].isidentifier():
        # Tuple unpacking: there is no single indexed variable to point at
        return {name: None for name in names if name.isidentifier()}
    resolved = _resolve_loop_variable(iterable_expression.strip(), loop_scopes)
    if resolved is None or not JINJA_INDEXABLE_CHAIN.match(resolved):
        return {names[0]: None}
    return {names[0]: f"{resolved}[0]"}


def _template_variable_uses(text: str) -> List[Tuple[str, Optional[str]]]:
    """Find every variable-looking chain in a DOCX template's Jinja tags.

    Walks the tags in document order so that `for` loops can be tracked: inside
    a loop body, references to the loop target are rewritten to point at the
    list being looped over (see :func:`_resolve_loop_variable`).

    Args:
        text (str): the full text of a DOCX template.

    Returns:
        List[Tuple[str, Optional[str]]]: each use of a variable chain, before any
        suffix mapping, in document order and with repeats. The second item is
        the loop item the chain was reached through, such as ``children[0]`` for
        ``child.school`` inside ``for child in children``, or None.
    """
    uses: List[Tuple[str, Optional[str]]] = []
    loop_scopes: List[Dict[str, Optional[str]]] = []

    def keep(chains: Iterable[str], through_loop_target: bool = True) -> None:
        for chain in chains:
            chain = _normalize_literal_subscripts(chain)
            resolved = _resolve_loop_variable(chain, loop_scopes)
            if not resolved:
                continue
            root = re.split(r"[.\[]", chain, maxsplit=1)[0]
            loop_item = (
                next(
                    (scope[root] for scope in reversed(loop_scopes) if root in scope),
                    None,
                )
                if through_loop_target
                else None
            )
            uses.append((resolved, loop_item))

    for match in JINJA_ANY_TAG.finditer(text):
        output, raw_statement = match.group(1), match.group(2)
        if output is not None:
            # Simple single variable use, i.e. `{{ users[0].name.first }}`
            simple = JINJA_SIMPLE_OUTPUT.match(output)
            if simple and _has_identifier_root(simple.group(1)):
                keep([simple.group(1)])
            else:
                # Something more involved, i.e. `{{ currency(some_amount) }}`.
                # Pull the variables out of the expression instead of dropping it.
                keep(_variables_in_jinja_expression(output))
            continue
        statement = JINJA_STATEMENT_PREFIX.sub("", raw_statement.strip())
        statement = JINJA_STATEMENT_SUFFIX.sub("", statement)
        for_match = JINJA_FOR_STATEMENT.match(statement)
        if for_match:
            targets, iterable_expression = for_match.group(1), for_match.group(2)
            # A nested `for grade in child.grades` names a collection, not a
            # value each child needs, so it is never a per-item attribute
            keep(
                _variables_in_jinja_expression(iterable_expression),
                through_loop_target=False,
            )
            loop_scopes.append(
                _loop_target_replacements(targets, iterable_expression, loop_scopes)
            )
            continue
        if statement == "endfor":
            if loop_scopes:
                loop_scopes.pop()
            continue
        conditional_match = JINJA_CONDITIONAL_STATEMENT.match(statement)
        if conditional_match:
            keep(_variables_in_jinja_expression(conditional_match.group(1)))
    return uses


def _raw_variables_from_template(text: str) -> List[str]:
    """The variable chains in a DOCX template, in the order it first uses them.

    See :func:`_template_variable_uses`.
    """
    # A dict keeps document order; a set made the fields, and so the screens,
    # come out in a different order on every run
    return list(
        dict.fromkeys(chain for chain, _loop_item in _template_variable_uses(text))
    )


def get_docx_loop_attribute_hints(text: str) -> Dict[str, List[str]]:
    """Return item attributes referenced through DOCX ``for`` loops over a list.

    A loop target such as ``child`` in ``for child in children`` represents any
    item in ``children``.  Unlike a literal reference to ``children[0]``, its
    attributes can safely be used in a generic ``children[i]`` completion rule.
    """
    found: Dict[str, List[str]] = {}
    for chain, loop_item in _template_variable_uses(text):
        list_match = re.fullmatch(r"([A-Za-z_]\w*)\[0\]", loop_item or "")
        if not list_match:
            continue
        settable = _settable_docx_variable(chain)
        prefix = f"{loop_item}."
        if not settable or not settable.startswith(prefix):
            continue
        attributes = found.setdefault(list_match.group(1), [])
        if chain.endswith(".address_block()") and "name.first" not in attributes:
            attributes.append("name.first")
        attribute = settable[len(prefix) :]
        if attribute and attribute not in attributes:
            attributes.append(attribute)
    return found


# Functions an author can wrap a variable in inside a DOCX template that say
# what the variable's datatype has to be. The hint applies to the first argument.
DOCX_FUNCTION_TYPE_HINTS = {
    "output_checkbox": "yesno",
    "yesno": "yesno",
    "noyes": "yesno",
    "currency": "currency",
    "format_date": "date",
    "nice_date": "date",
}
DOCX_HINTING_FUNCTION_CALL = re.compile(
    r"\b(" + "|".join(sorted(DOCX_FUNCTION_TYPE_HINTS)) + r")\s*\("
)


def _first_argument(expression: str, open_paren: int) -> Optional[str]:
    """Return the first argument of a call whose `(` is at `open_paren`."""
    depth = 0
    for index in range(open_paren, len(expression)):
        character = expression[index]
        if character in "([{":
            depth += 1
        elif character in ")]}":
            depth -= 1
            if depth == 0:
                return expression[open_paren + 1 : index].strip()
        elif character == "," and depth == 1:
            return expression[open_paren + 1 : index].strip()
    return None


def get_docx_function_type_hints(text: str) -> Dict[str, str]:
    """Read datatypes off the display functions a DOCX template wraps variables in.

    `{{ output_checkbox(agrees_to_terms) }}` can only be rendered from a yes/no
    answer, and `{{ currency(filing_fee) }}` from a currency one, so the author
    has already told us the datatype without filling anything in.

    Args:
        text (str): the full text of a DOCX template.

    Returns:
        Dict[str, str]: settable variable name -> Weaver field type.
    """
    hints: Dict[str, str] = {}
    loop_scopes: List[Dict[str, Optional[str]]] = []
    for match in JINJA_ANY_TAG.finditer(text):
        if match.group(1) is None:
            statement = JINJA_STATEMENT_PREFIX.sub("", match.group(2).strip())
            statement = JINJA_STATEMENT_SUFFIX.sub("", statement)
            for_match = JINJA_FOR_STATEMENT.match(statement)
            if for_match:
                loop_scopes.append(
                    _loop_target_replacements(
                        for_match.group(1), for_match.group(2), loop_scopes
                    )
                )
                continue
            if statement == "endfor":
                if loop_scopes:
                    loop_scopes.pop()
                continue
            expression = statement
        else:
            expression = match.group(1)
        for call in DOCX_HINTING_FUNCTION_CALL.finditer(expression):
            argument = _first_argument(expression, call.end() - 1)
            if not argument or not JINJA_INDEXABLE_CHAIN.match(argument):
                continue
            resolved = _resolve_loop_variable(argument, loop_scopes)
            if not resolved:
                continue
            settable = _settable_docx_variable(resolved)
            if settable:
                hints[settable] = DOCX_FUNCTION_TYPE_HINTS[call.group(1)]
    return hints


# An item of an uploaded file list: `exhibits[0].filename`
DOCX_UPLOADED_FILE_ATTRIBUTE = re.compile(
    r"^([A-Za-z_]\w*)\[0\]\.(?:filename|url_for|path|extension|mimetype|pngs?|size_in_bytes)$"
)
# `{% if appendix.exhibits.there_are_any %}`: `appendix` is an AssemblyLine
# ALExhibitDocument, whose uploads AssemblyLine asks for itself
DOCX_EXHIBIT_ATTRIBUTE = re.compile(r"^([A-Za-z_]\w*)\.exhibits(?:$|[.\[])")
# `{{p include_docx_template('summary.docx') }}` pulls another template in
DOCX_INCLUDED_TEMPLATE = re.compile(r"include_docx_template\(\s*['\"]([^'\"]+)['\"]")
# Word's curly quotes, as the straight ones Jinja reads them as
_CURLY_TO_STRAIGHT_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})


def straighten_quotes(text: str) -> str:
    """`text` with Word's curly quotes as the straight ones Jinja reads them as.

    Word autocorrects the quotes an author types, and mixes them, so
    `x[‘Inputs']` is one string to Jinja. The template scanners only handle
    straight quotes.
    """
    return text.translate(_CURLY_TO_STRAIGHT_QUOTES)


def docx_template_text(path: str) -> str:
    """The text of a DOCX template, as the template scanners read it."""
    with docx2python(path) as document:
        return straighten_quotes(document.text or "")


_JINJA_CHAIN = r"[A-Za-z_]\w*(?:\[[^\[\]]*\]|\.[A-Za-z_]\w*)*"
_JINJA_QUOTED = r"""(?:'[^']*'|"[^"]*")"""
_COMPARED_TO_LITERAL = re.compile(
    rf"({_JINJA_CHAIN})\s*(?:==|!=)\s*({_JINJA_QUOTED})"
    rf"|({_JINJA_QUOTED})\s*(?:==|!=)\s*({_JINJA_CHAIN})"
)
_IN_LITERAL_LIST = re.compile(
    rf"({_JINJA_CHAIN})\s+(?:not\s+)?in\s*[\[\(]((?:\s*{_JINJA_QUOTED}\s*,?)+)[\]\)]"
)
_CHECKBOX_METHOD = re.compile(
    rf"({_JINJA_CHAIN})\.(?:true_values|false_values|any_true|all_true|all_false)\s*\("
)
_KEYED_LOOKUP = re.compile(rf"({_JINJA_CHAIN}?)\[\s*({_JINJA_QUOTED})\s*\]")
# `i` is the attachment's preview/final marker, not something to ask about
_NOT_TEMPLATE_VARIABLES = frozenset({"i", "loop"})


def _choice_label(value: str) -> str:
    """How to show a template's literal value as a choice."""
    if "_" in value or value == value.lower():
        return option_label(value)
    return value


def docx_choice_lines(kind: str, values: Sequence[str]) -> List[str]:
    """The `choices:` lines for a choice the template's own logic revealed.

    The value of each choice has to be the template's literal exactly, since
    that is what `{% if fee_option == 'pay' %}` compares against.
    """
    if kind == "yesno_value":
        value = values[0]
        return [
            f"{json.dumps('Yes')}: {json.dumps(value)}",
            f"{json.dumps('No')}: {json.dumps('not_' + varname(value).lower())}",
        ]
    return [
        f"{json.dumps(_choice_label(value))}: {json.dumps(value)}" for value in values
    ]


def get_docx_choice_hints(text: str) -> Dict[str, Tuple[str, List[str]]]:
    """Find the variables whose choices a DOCX template's own logic spells out.

    * `{% if fee_option == 'pay' %}` and `== 'waiver'`: a radio with those two
      choices (kind `radio`).
    * A single `{% if filer_role == 'attorney' %}`: a yes/no question whose
      "yes" stores `attorney`, so the comparison still works (`yesno_value`).
    * `{% if evaluations['Other'] %}`, `{% for key in evaluations %}` with
      `evaluations[key]`, or `evaluations.true_values()`: checkboxes, whose
      choices are the keys the template names (`checkboxes`).

    Args:
        text (str): the full text of a DOCX template.

    Returns:
        Dict[str, Tuple[str, List[str]]]: variable -> (kind, values in order).
    """
    compared: Dict[str, List[str]] = {}
    keys: Dict[str, List[str]] = {}
    tested_keyed: Set[str] = set()
    printed_keyed: Set[str] = set()
    checkbox_roots: Set[str] = set()
    loop_targets: Dict[str, str] = {}

    def add(store: Dict[str, List[str]], name: str, value: str) -> None:
        values = store.setdefault(name, [])
        if value not in values:
            values.append(value)

    for match in JINJA_ANY_TAG.finditer(text):
        output, statement = match.group(1), match.group(2)
        body = output if output is not None else statement
        for keyed in _KEYED_LOOKUP.finditer(body):
            root = keyed.group(1)
            add(keys, root, keyed.group(2)[1:-1])
            (printed_keyed if output is not None else tested_keyed).add(root)
        for method in _CHECKBOX_METHOD.finditer(body):
            checkbox_roots.add(method.group(1))
        if output is not None:
            continue
        statement = JINJA_STATEMENT_PREFIX.sub("", statement.strip())
        statement = JINJA_STATEMENT_SUFFIX.sub("", statement)
        for_match = JINJA_FOR_STATEMENT.match(statement)
        if for_match:
            target = for_match.group(1).strip()
            if target.isidentifier():
                loop_targets[target] = for_match.group(2).strip()
            continue
        for target, iterable in loop_targets.items():
            if re.search(
                re.escape(iterable) + r"\[\s*" + re.escape(target) + r"\s*\]", statement
            ):
                checkbox_roots.add(iterable)
        for comparison in _COMPARED_TO_LITERAL.finditer(statement):
            name = comparison.group(1) or comparison.group(4)
            literal = comparison.group(2) or comparison.group(3)
            add(compared, name, literal[1:-1])
        for membership in _IN_LITERAL_LIST.finditer(statement):
            for literal in re.findall(_JINJA_QUOTED, membership.group(2)):
                add(compared, membership.group(1), literal[1:-1])

    hints: Dict[str, Tuple[str, List[str]]] = {}
    for root, root_keys in keys.items():
        # Keys that are only ever tested, never printed, are boxes to tick
        if root in checkbox_roots or (
            root in tested_keyed and root not in printed_keyed
        ):
            hints[_normalize_literal_subscripts(root)] = ("checkboxes", root_keys)
    for name, values in compared.items():
        name = _normalize_literal_subscripts(name)
        root = re.split(r"[.\[]", name, maxsplit=1)[0]
        if name in hints or root in _NOT_TEMPLATE_VARIABLES or root in loop_targets:
            continue
        hints[name] = ("radio" if len(values) > 1 else "yesno_value", values)
    return hints


def get_docx_boolean_variables(text: str) -> Set[str]:
    """Find the variables a DOCX template tests for truthiness.

    `{%p if applicant_is_veteran %}` only makes sense if the variable is a
    yes/no answer, so the Weaver can offer a better datatype guess than "text".
    Only conditions made up entirely of plain variables joined by `and`/`or`
    and negated with `not` count. Anything with a comparison, a literal, a
    filter or an `in`/`is` test is left alone, because `{% if count > 2 %}`
    says nothing about `count` being a boolean.

    Args:
        text (str): the full text of a DOCX template.

    Returns:
        Set[str]: the settable variable names used as bare truthiness tests.
    """
    booleans: Set[str] = set()
    loop_scopes: List[Dict[str, Optional[str]]] = []
    for match in JINJA_ANY_TAG.finditer(text):
        if match.group(1) is not None:
            continue
        statement = JINJA_STATEMENT_PREFIX.sub("", match.group(2).strip())
        statement = JINJA_STATEMENT_SUFFIX.sub("", statement)
        for_match = JINJA_FOR_STATEMENT.match(statement)
        if for_match:
            loop_scopes.append(
                _loop_target_replacements(
                    for_match.group(1), for_match.group(2), loop_scopes
                )
            )
            continue
        if statement == "endfor":
            if loop_scopes:
                loop_scopes.pop()
            continue
        conditional_match = JINJA_CONDITIONAL_STATEMENT.match(statement)
        if not conditional_match:
            continue
        condition = conditional_match.group(1)
        # Strip out the boolean operators and grouping we do allow; whatever is
        # left has to be nothing but variable chains for the guess to hold.
        remainder = re.sub(r"\b(?:not|and|or)\b|[()]", " ", condition)
        chains = JINJA_VARIABLE_CHAIN.findall(remainder)
        # Anything left over once the chains are removed is an operator, a
        # literal or a filter, and the guess no longer holds
        if not chains or re.sub(r"\s+", "", remainder) != "".join(chains):
            continue
        # A leftover reserved word means a test or membership check, i.e.
        # `x is defined` or `x in y`, which says nothing about x being boolean
        if any(
            re.split(r"[.\[]", chain, maxsplit=1)[0] in JINJA_NON_VARIABLE_WORDS
            or keyword.iskeyword(re.split(r"[.\[]", chain, maxsplit=1)[0])
            for chain in chains
        ):
            continue
        for chain in chains:
            resolved = _resolve_loop_variable(chain, loop_scopes)
            if not resolved:
                continue
            settable = _settable_docx_variable(resolved)
            if settable and not _has_known_person_suffix(settable):
                booleans.add(settable)
    return booleans


def _has_known_person_suffix(
    variable: str,
    reserved_suffixes_map=generator_constants.RESERVED_SUFFIXES_MAP,
) -> bool:
    """True if the variable ends in an AssemblyLine attribute we already know the type of.

    `{% if users[0].name.first %}` is a template guarding against a missing
    name, not a sign that `users[0].name.first` is a yes/no answer.
    """
    return any(
        suffix.startswith(".") and variable.endswith(suffix)
        for suffix in set(reserved_suffixes_map.values())
    )


def get_docx_variables(text: str) -> set:
    """
    Given the string from a docx file with fairly simple
    code), returns a list of everything that looks like a jinja variable in the string.

    Limits: some attributes and methods might not be designed to be directly
    assigned in docassemble. Methods are stripped, but you may be left with
    something you didn't intend. This is only going to help reach a draft interview.

    Special handling for methods that look like they belong to Individual/Address classes.
    """
    return set(docx_variables_in_order(text))


def docx_variables_in_order(text: str) -> List[str]:
    """:func:`get_docx_variables`, in the order the template first uses them.

    Args:
        text (str): the full text of a DOCX template.

    Returns:
        List[str]: the settable variables, without repeats.
    """
    fields: Dict[str, None] = {}
    for possible_var in _raw_variables_from_template(text):
        if possible_var.endswith(".address_block()"):
            fields.setdefault(
                possible_var[: -len(".address_block()")] + ".name.first", None
            )
        settable_var = _settable_docx_variable(possible_var)
        if settable_var:
            fields.setdefault(settable_var)
    return list(fields)


def _settable_docx_variable(possible_var: str) -> Optional[str]:
    """Turn one raw template reference into the variable an interview can set.

    Args:
        possible_var (str): a variable chain as it appears in the template.

    Returns:
        Optional[str]: the settable variable name, or None if the chain isn't
        something a question could define.
    """
    # If no suffix exists, it's just the whole string
    prefix = re.findall(r"([^.]*)(?:\..+)*", possible_var)
    if not prefix[0]:
        return None  # This should never occur as they're all strings
    prefix_with_key = prefix[0]  # might have brackets

    prefix_root = re.sub(r"\[.+\]", "", prefix_with_key)  # no brackets
    # Filter out non-identifiers (invalid variable names), like functions
    if not prefix_root.isidentifier():
        return None

    if re.search(r"\.service_address(?:\.|$)", possible_var):
        if possible_var.endswith(".service_address.county"):
            return possible_var
        return re.sub(
            r"\.service_address(?:\..*)?$", ".service_address.address", possible_var
        )

    if ".mailing_address" in possible_var:  # a mailing address
        if ".mailing_address.county" in possible_var:  # a county is special
            return possible_var
        # all other mailing addresses (replaces .zip and such)
        return re.sub(r"\.mailing_address.*", ".mailing_address.address", possible_var)

    # Help gathering actual address as an attribute when document says something
    # like address.block()
    if ".address" in possible_var:  # an address
        if ".address.county" in possible_var:  # a county is special
            return possible_var
        # all other addresses and methods on addresses (replaces .address_block() and .address.block())
        return re.sub(r"\.address.*", ".address.address", possible_var)

    if ".name" in possible_var:  # a name
        if ".name.text" in possible_var:  # Names for non-Individuals
            return possible_var
        # Names for Individuals
        return re.sub(r"\.name.*", ".name.first", possible_var)

    # Replace any methods at the end of the variable with the attributes they use
    possible_var = substitute_suffix(
        possible_var, generator_constants.DISPLAY_SUFFIX_TO_SETTABLE_SUFFIX
    )
    return re.sub(r"(.*)\..*\(.*\)", "\\1", possible_var)


########################################################
# Map names code


def map_raw_to_final_display(
    label: str,
    document_type: str = "pdf",
    reserved_whole_words=generator_constants.RESERVED_WHOLE_WORDS,
    custom_people_plurals_map: Optional[Dict[str, str]] = None,
    reserved_prefixes=generator_constants.RESERVED_PREFIXES,
    undefined_person_prefixes=generator_constants.UNDEFINED_PERSON_PREFIXES,
    reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    reserved_suffixes_map=generator_constants.RESERVED_SUFFIXES_MAP,
) -> str:
    """For a given set of specific cases, transform a
    PDF field name into a standardized object name
    that will be the value for the attachment field."""
    if not custom_people_plurals_map:
        custom_people_plurals_map = {}
    if document_type.lower() == "docx" or "." in label:
        return label  # don't transform DOCX variables

    # Turn spaces into `_`, strip non identifier characters
    label = varname(label)

    # Remove multiple appearance indicator, e.g. '__4' of 'users__4'
    label = remove_multiple_appearance_indicator(label)

    if (
        label in reserved_whole_words
        or label in reserved_pluralizers_map.values()
        or label in undefined_person_prefixes
        or label in custom_people_plurals_map.values()
    ):
        return label

    # Break up label into its parts: prefix, digit, the rest
    all_prefixes = list(reserved_prefixes) + list(custom_people_plurals_map.values())
    label_groups = get_reserved_label_parts(all_prefixes, label)

    # If no matches to automateable labels were found, or the rest isn't an
    # attribute the Weaver knows (`user0_unknown`), use the label as it is
    if (
        label_groups is None
        or label_groups[1] == ""
        or label_groups[3] not in ("", *reserved_suffixes_map)
    ):
        return label

    prefix = label_groups[1]
    # Map prefix to an adjusted version
    # At the moment, turn any singulars into plurals if needed, e.g. 'user' into 'users'
    adjusted_prefix = reserved_pluralizers_map.get(prefix, prefix)
    adjusted_prefix = custom_people_plurals_map.get(prefix, adjusted_prefix)
    # With reserved plurals, we're always using an index
    # of the plural version of the prefix of the label
    if (
        adjusted_prefix in reserved_pluralizers_map.values()
        or adjusted_prefix in custom_people_plurals_map.values()
    ):
        digit_str = label_groups[2]
        if digit_str == "":
            index = "[0]"
        else:
            try:
                digit = int(digit_str)
            except ValueError as ex:
                main_issue = f"{digit_str} is not a digit"
                err_str = f"Full issue: {ex}. This is likely a developer error! Please [let us know](https://github.com/SuffolkLITLab/docassemble.ALWeaver/issues/new)!"
                raise ParsingException(main_issue, err_str)

            if digit == 0:
                correct_label = adjusted_prefix + "1" + label_groups[3]
                main_issue = "Cannot get the 0th item in a list"
                err_str = f'The "{label}" label refers to the 0th item in a list, when it is likely meant the 1st item. You should replace that label with "{correct_label}".'
                url = "https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/label_variables/#special-situation-for-names-of-people-in-pdfs"
                raise ParsingException(main_issue, err_str, url)
            else:
                index = "[" + str(digit - 1) + "]"
    else:
        digit_str = ""
        index = ""

    # AssemblyLine's court is `trial_court`; it keeps `courts[0] = trial_court`
    # only so older interviews still work
    if adjusted_prefix == "courts" and index == "[0]":
        adjusted_prefix, index = "trial_court", ""

    # it's just a standalone, like "defendant", or it's a numbered singular
    # prefix, e.g. user3
    if label == prefix or label == prefix + digit_str:
        return adjusted_prefix + index  # Return the pluralized standalone variable

    suffix = label_groups[3]
    # Get the mapped suffix attribute if present, else just use the same suffix
    suffix_as_attribute = reserved_suffixes_map.get(suffix, suffix)
    return "".join([adjusted_prefix, index, suffix_as_attribute])


def is_reserved_docx_label(
    label: str,
    docx_only_suffixes=generator_constants.DOCX_ONLY_SUFFIXES,
    reserved_whole_words=generator_constants.RESERVED_WHOLE_WORDS,
    undefined_person_prefixes=generator_constants.UNDEFINED_PERSON_PREFIXES,
    reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    reserved_suffixes_map=generator_constants.RESERVED_SUFFIXES_MAP,
    allow_singular_suffixes=generator_constants.ALLOW_SINGULAR_SUFFIXES,
) -> bool:
    """Given a string, will return whether the string matches
    reserved variable names. `label` must be a string."""
    if label in reserved_whole_words:
        return True

    # Everything before the first period and everything from the first period to the end
    label_parts = re.findall(r"([^.]*)(\..*)*", label)

    # test for existence (empty strings result in a tuple)
    if not label_parts[0]:
        return False
    # The prefix, ensuring no key or index
    # Not sure this handles keys/attributes
    prefix = re.sub(r"\[.+\]", "", label_parts[0][0])
    is_reserved = (
        prefix in reserved_pluralizers_map.values()
        or prefix in undefined_person_prefixes
    )

    if is_reserved:
        suffix = label_parts[0][1]
        if not suffix:  # If only the prefix
            return True
        # If the suffix is also reserved
        # Regex for finding all exact matches of docx suffixes
        docx_only_suffixes_regex = "^" + "$|^".join(docx_only_suffixes) + "$"
        docx_suffixes_matches = re.findall(docx_only_suffixes_regex, suffix)
        if (
            suffix in reserved_suffixes_map.values() or len(docx_suffixes_matches) > 0
        ) and (prefix in allow_singular_suffixes or label_parts[0][0].endswith("]")):
            # We do NOT want users.address.address to match, only users[0].address.address
            # but we do allow trial_court.address.address. Make sure we don't overmatch
            return True

    # For all other cases
    return False


############################
#  Identify reserved PDF labels
############################
def is_reserved_label(
    label,
    reserved_whole_words=generator_constants.RESERVED_WHOLE_WORDS,
    reserved_prefixes=generator_constants.RESERVED_PREFIXES,
    reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    reserved_suffixes_map=generator_constants.RESERVED_SUFFIXES_MAP,
) -> bool:
    """Given a PDF label, returns whether the label fully
    matches a reserved prefix or a reserved prefix with a
    reserved suffix"""

    # Get rid of all multi-appearance indicators, e.g. '__4' of 'user_name__4'
    # Doesn't matter if it's a first appearance or more
    label = remove_multiple_appearance_indicator(label)

    if label in reserved_whole_words:
        return True
    # For the sake of time, this is the fastest way to get around something being plural
    if label in reserved_pluralizers_map.values():
        return True

    # Break up label into its parts
    label_groups = get_reserved_label_parts(reserved_prefixes, label)
    # If no other matches to reserved prefixes were found
    if label_groups is None or label_groups[1] == "":
        return False
    # If there are no suffixes, just the reserved prefix
    suffix = label_groups[3]
    if suffix == "":
        return True

    return suffix in reserved_suffixes_map


############################
#  Label processing helper functions
############################
def remove_multiple_appearance_indicator(label: str) -> str:
    return re.sub(r"_{2,}\d+", "", label)


def substitute_suffix(
    label: str, display_suffixes: Dict[str, str] = generator_constants.FULL_DISPLAY
) -> str:
    """Map attachment/displayable attributes or methods into interview order
    attributes. For example, `.address()` will become `.address.address`"""
    for suffix in display_suffixes:
        match_regex = re.compile(".*" + suffix)
        if re.match(match_regex, label):
            sub_regex = re.compile(suffix)
            new_label = re.sub(sub_regex, display_suffixes[suffix], label)
            return new_label
    return label


# A PDF field named like Python, with the index written out: `users[0]_signature`
EXPLICIT_INDEX_FIELD_NAME = re.compile(r"^([A-Za-z_]+)\[(\d+)\](.*)$")


def one_based_field_names(
    field_names: Iterable[str],
    reserved_prefixes=generator_constants.RESERVED_PREFIXES,
    reserved_pluralizers_map=generator_constants.RESERVED_PLURALIZERS_MAP,
    reserved_suffixes_map=generator_constants.RESERVED_SUFFIXES_MAP,
) -> Tuple[Dict[str, str], List[str]]:
    """Respell one template's zero-based people fields the one-based way.

    The labelling convention counts people from 1, so `users1_name_first` is
    the first user. Some authors count from 0 instead: either a whole series
    (`users0_name_first`, `users1_name_first`, ...) or Python-style names like
    `users[0]_signature`. Both used to stop generation. Rewriting them up front
    means every later step only ever sees the convention it already handles,
    while the attachment block keeps the PDF's own field names.

    A series is only treated as zero-based when its `0` field is one the
    Weaver would actually map; `user0_unknown` stays a plain variable. The
    decision is made per prefix, for one template, so another template that
    counts from 1 is unaffected.

    Args:
        field_names (Iterable[str]): every field name in one PDF.

    Returns:
        Tuple[Dict[str, str], List[str]]: the raw names to respell, mapped to
        their one-based spelling, and the prefixes found counting from 0.
    """
    names = list(field_names)
    prefixes = list(reserved_prefixes)
    renames: Dict[str, str] = {}

    def mappable(groups: "re.Match[str]") -> bool:
        suffix = remove_multiple_appearance_indicator(groups.group(3))
        return suffix == "" or suffix in reserved_suffixes_map

    for name in names:
        explicit = EXPLICIT_INDEX_FIELD_NAME.match(name)
        if explicit:
            renames[name] = (
                f"{explicit.group(1)}{int(explicit.group(2)) + 1}{explicit.group(3)}"
            )

    zero_based: Set[str] = set()
    for name in names:
        if name in renames:
            continue
        groups = get_reserved_label_parts(prefixes, varname(name))
        if groups and groups.group(2) == "0" and mappable(groups):
            zero_based.add(
                reserved_pluralizers_map.get(groups.group(1), groups.group(1))
            )

    for name in names:
        if name in renames:
            continue
        groups = get_reserved_label_parts(prefixes, varname(name))
        if not groups or groups.group(2) == "":
            continue
        plural = reserved_pluralizers_map.get(groups.group(1), groups.group(1))
        if plural in zero_based:
            renames[name] = (
                f"{groups.group(1)}{int(groups.group(2)) + 1}{groups.group(3)}"
            )
    return renames, sorted(zero_based)


# Words that say a field is a checkbox, rather than which choice it is
CHECKBOX_TYPE_WORDS = frozenset({"yesno", "checkbox", "check", "box", "cb", "x"})


def _options_are_parallel_questions(options: Sequence[str]) -> bool:
    """True if what's left after a shared prefix names questions, not choices.

    `fmv_yesno` and `fmv_authorization_yesno` share `fmv_`, but what's left,
    `yesno` and `authorization_yesno`, ends the same way: these are two
    separate yes/no questions named by a pattern, not two answers to one.
    """
    if any(option in CHECKBOX_TYPE_WORDS or not option for option in options):
        return True
    last_words = {option.rsplit("_", 1)[-1] for option in options}
    return len(last_words) == 1 and all("_" in option for option in options)


def _place_details_after_controls(
    screens: Dict[str, List[str]], shown_after: Mapping[str, str]
) -> None:
    """Move each "please explain" field onto its control's screen, just after it.

    `show if` only reacts on the screen where the control is, so the two have
    to be asked together. Screens left empty by the move are dropped.
    """
    for detail, control in shown_after.items():
        home = next((t for t, v in screens.items() if control in v), None)
        if home is None:
            continue
        for variables in screens.values():
            if detail in variables:
                variables.remove(detail)
        screens[home].insert(screens[home].index(control) + 1, detail)
    for title in [t for t, v in screens.items() if not v]:
        del screens[title]


def _place_detail_definitions_after_controls(
    screen_list: List[Screen], shown_after: Mapping[str, str]
) -> None:
    """:func:`_place_details_after_controls`, for screens the AI drafted."""
    titles = [f"{index}" for index in range(len(screen_list))]
    by_title = {
        title: [str(entry.get("field")) for entry in screen.get("fields", []) or []]
        for title, screen in zip(titles, screen_list)
    }
    definitions = {
        str(entry.get("field")): entry
        for screen in screen_list
        for entry in screen.get("fields", []) or []
    }
    _place_details_after_controls(by_title, shown_after)
    kept = []
    for title, screen in zip(titles, screen_list):
        if title in by_title:
            screen["fields"] = [definitions[name] for name in by_title[title]]
            kept.append(screen)
    screen_list[:] = kept


def _name_words(name: str) -> List[str]:
    return [word for word in re.split(r"[_\.\[\]'\" ]+", name.lower()) if word]


# Words that don't say what a field is about, for matching a field to its control
_NOT_TOPIC_WORDS = (
    FILLER_NAME_WORDS
    | CHECKBOX_TYPE_WORDS
    | {
        "other",
        "explain",
        "explanation",
        "specify",
        "describe",
        "description",
        "details",
        "text",
        "please",
        "yes",
        "no",
    }
)


_NEGATING_WORDS = frozenset({"not", "no", "dont", "never"})
# Words that say a field holds the details of an answer
_DETAIL_WORDS = frozenset(
    {
        "explain",
        "explanation",
        "explination",
        "specify",
        "describe",
        "description",
        "details",
        "detail",
        "reason",
        "reasons",
    }
)


def _names_an_other_detail(name: str) -> bool:
    """True for `type_of_proceeding_other` or `other_relief_description`.

    "Other" is often just an adjective: `other_case_1_docket` is about some
    other case, not the details of an "Other" answer, so it needs a word like
    "explain" too, unless "other" is the last word of the name.
    """
    words = _name_words(name)
    return "other" in words and (
        words[-1] == "other" or bool(set(words) & _DETAIL_WORDS)
    )


def _topic_words(name: str) -> Set[str]:
    return {
        word
        for word in _name_words(name)
        if word not in _NOT_TOPIC_WORDS and not word.isdigit()
    }


def _shared_name_prefix(first: str, second: str) -> str:
    """The name two checkboxes share, up to an underscore, if it names a topic.

    `notice_type_mail` and `notice_type_email` share `notice_type_`. A shared
    part made only of words like `is_` or `user_has_` says nothing about what
    the boxes are about, so it doesn't count.
    """
    first_words, second_words = first.split("_"), second.split("_")
    shared: List[str] = []
    for first_word, second_word in zip(first_words[:-1], second_words[:-1]):
        if first_word != second_word:
            break
        shared.append(first_word)
    if not shared or all(
        word in FILLER_NAME_WORDS or word.isdigit() for word in shared
    ):
        return ""
    return "_".join(shared) + "_"


def get_reserved_label_parts(prefixes: list, label: str):
    """
    Return an re.matches object for all matching variable names,
    like user1_something, etc.
    """
    return re.search(r"^(" + "|".join(prefixes) + r")(\d*)(.*)", label)


def exhibit_document_title(name: str) -> str:
    """A title for an exhibit document: `record_appendix_document` -> "Record appendix"."""
    words = re.sub(r"_(document|doc|attachment)$", "", name).replace("_", " ").strip()
    if not words:
        return name.replace("_", " ").capitalize()
    if words != name.replace("_", " ") and " " not in words:
        # `impounded_document` -> "Impounded documents", not just "Impounded"
        words += " documents"
    return words.capitalize()


def using_string(params: dict, elements_as_variable_list: bool = False) -> str:
    """
    Create a text representation of a .using method of a DAObject class.
    Provide a dictionary of parameters as an argument.
    Returns a string like: ".using(param='value', param2=True, param3=3)"
    given a dictionary of {"param":"value","param2":True, "param3":3}.

    Parameters will be converted using `repr`.
    Special case: the parameter "elements" given a list of strings will
    be rendered as a list of variables instead if elements_as_variable_list=True.

    TODO: this is relatively rigid, but is simplest for current needs. Could easily
    adjust the template or not use this function.
    """
    if not params or len(params) < 1:
        return ""
    retval = ".using("
    params_string_builder = []
    for param in params:
        if elements_as_variable_list and param == "elements":
            params_string_builder.append(
                "elements=[" + ",".join([str(p) for p in params[param]]) + "]"
            )
        else:
            params_string_builder.append(str(param) + "=" + repr(params[param]))
    retval += ",".join(params_string_builder)
    return retval + ")"


def pdf_field_type_str(field) -> str:
    """Gets a human readable string from a PDF field code, like '/Btn'"""
    # The type lives at index 4, so a shorter tuple has nothing to report
    if not isinstance(field, tuple) or len(field) < 5 or not isinstance(field[4], str):
        return ""
    else:
        if field[4] == "/Sig":
            return "Signature"
        elif field[4] == "/Btn":
            return "Checkbox"
        elif field[4] == "/Tx":
            return "Text"
        elif field[4] == "/Ch":
            return "Drop-down or list box :skull-crossbones:"
        else:
            return ":skull-crossbones:"


######################################
# Recognizing errors with PDF and DOCX files and variable names
######################################


def is_valid_python(code: str) -> bool:
    try:
        ast.parse(code)
    except SyntaxError:
        return False
    return True


def bad_name_reason(field: DAField) -> Optional[str]:
    """Returns if a PDF or DOCX field name is valid for AssemblyLine or not"""
    if field.source_document_type == "docx":
        # We can't map DOCX fields to valid variable names, but we can tell if they are valid expressions
        # TODO(brycew): this needs more work, we already filter out bad names in get_docx_variables()
        if matching_reserved_names({field.variable}, keywords_and_builtins_only=True):
            return f"`{field.variable}` is a [reserved Python keyword](https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/framework/reserved_keywords) and cannot be used as a variable name"
        if not is_valid_python(field.variable):
            return f"`{ field.variable }` is not a valid python expression"
        return None
    else:
        if matching_reserved_names({field.variable}):
            return f"`{ field.variable }` is already used with a [different meaning](https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/framework/reserved_keywords) in Python, Docassemble, or the AssemblyLine package"
        if len(field.variable) == 0:
            if len(field.raw_field_names) == 0:
                start = f"A { field.field_type_guess } field has no name. "
            if len(field.raw_field_names) == 1:
                start = f"A { field.field_type_guess } field has no name. In the PDF, it is called "
            else:
                start = f"Some { field.field_type_guess } fields have no name. In the PDF, they are called "
            if len(field.raw_field_names) > 0:
                start += (
                    comma_and_list(
                        [n.replace("`", r"\`") for n in field.raw_field_names]
                    )
                    + ". "
                )
            return (
                start
                + "All field names should be in [snake case](https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/naming#pdf-variables--snake_case)."
            )
        # log(field[0], "console")
        python_var = map_raw_to_final_display(
            remove_multiple_appearance_indicator(varname(field.variable)),
            document_type="pdf",
        )
        if len(python_var) == 0:
            return f"`{ field.variable }`, the { field.field_type_guess } field, should be in [snake case](https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/naming#pdf-variables--snake_case) and use alphabetical characters"
        return None


ValidationError = Tuple[str, Union[str, ParsingException]]


def get_pdf_validation_errors(document: DAFile) -> Optional[ValidationError]:
    try:
        fields = DAFieldList()
        fields.add_fields_from_file(document)
    except ParsingException as ex:
        return ("parsing_exception", ex)
    except PDFSyntaxError:
        return ("invalid_pdf", "Invalid PDF")
    except PSEOF:
        return (
            "pseof",
            "File appears incomplete (PSEOF error). Is this a valid PDF file?",
        )
    except:
        return ("unknown", "Unknown error reading PDF file. Is this a valid PDF?")
    try:
        pdf_concatenate(document, document)
    except:
        return (
            "concatenation_error",
            "Unknown error concatenating PDF file to itself. The file may be invalid.",
        )
    return None


def get_docx_validation_errors(document: DAFile) -> Optional[ValidationError]:
    try:
        fields = DAFieldList()
        fields.add_fields_from_file(document)
    except (BadZipFile, KeyError):
        return ("bad_docx", "Error opening DOCX. Is this a valid DOCX file?")
    try:
        pdf_concatenate(document)
    except:
        return (
            "unable_to_convert_to_pdf",
            "Unable to convert to PDF. Is this is a valid DOCX file?",
        )
    return None


def get_help_document_text(document: DAFile) -> str:
    """
    Extract readable text from an uploaded PDF or DOCX help document.
    Returns an empty string when text cannot be extracted.
    """
    if not document or not hasattr(document, "path"):
        return ""

    filename = str(getattr(document, "filename", "") or "").lower()
    try:
        if filename.endswith(".pdf"):
            return extract_text(document.path()) or ""
        if filename.endswith(".docx"):
            return docx2python(document.path()).text or ""
    except (PDFSyntaxError, PSEOF, BadZipFile, KeyError, ValueError):
        return ""
    except Exception:
        return ""
    return ""


def get_variable_name_warnings(fields: Iterable[DAField]) -> Iterable[str]:
    """
    If any fields have invalid variable names, get a list of those reasons.
    """
    return [
        reason
        for reason in (bad_name_reason(field) for field in fields)
        if reason is not None
    ]


def get_unhandled_field_type_warnings(fields: Iterable[DAField]) -> List[str]:
    """Explain any fields whose PDF input type Docassemble can't fill.

    Drop-downs and list boxes are the common case: they look like ordinary text
    fields once the interview runs, so without a warning the author only finds
    out when the finished PDF comes back blank.

    Args:
        fields (Iterable[DAField]): the fields read from the uploaded templates.

    Returns:
        List[str]: one sentence per problem field.
    """
    return [
        reason
        for reason in (field.unhandled_type_reason() for field in fields)
        if reason is not None
    ]


def field_name_is_usable(field_name: str) -> bool:
    """True if a PDF field name can already be used as it is.

    A name that is a lowercase snake_case identifier needs no help, and one
    that already follows the AssemblyLine conventions needs even less. Renaming
    those is not an improvement -- FormFyxer drops the index from
    `users1_name_first`, which is how two different people end up sharing one
    variable.
    """
    if not field_name:
        return False
    if is_reserved_label(field_name):
        return True
    return bool(re.match(r"^[a-z][a-z0-9_]*$", field_name))


def suggested_field_renames(field_names: Sequence[str]) -> List[Tuple[str, str]]:
    """The renames worth applying to a PDF's field names, oldest name first.

    FormFyxer's renamer is deliberately aggressive: it rewrites every field,
    strips the index off AssemblyLine names, and disambiguates collisions with
    a `__1`/`__2` suffix -- which is exactly the marker the Weaver strips back
    off, so the two fields end up writing the same answer. This narrows it to
    the names that actually need help and drops any rename that would make two
    fields share a variable.

    Args:
        field_names (Sequence[str]): the field names currently in the PDF.

    Returns:
        List[Tuple[str, str]]: `(old name, new name)` pairs to apply.
    """
    if not field_names:
        return []
    try:
        new_names, _confidence = formfyxer.fallback_rename_fields(list(field_names))
    except Exception as exc:
        log(f"Unable to suggest field renames: {exc!r}")
        return []

    def variable_for(name: str) -> str:
        """The variable a field name ends up writing to."""
        stripped = remove_multiple_appearance_indicator(varname(name))
        try:
            return map_raw_to_final_display(stripped)
        except ParsingException:
            return stripped

    # Anything we are leaving alone still occupies its variable
    taken = {variable_for(name) for name in field_names if field_name_is_usable(name)}
    renames: List[Tuple[str, str]] = []
    for old_name, new_name in zip(field_names, new_names):
        if field_name_is_usable(old_name) or new_name == old_name:
            continue
        # FormFyxer adds `__1`/`__2` to break ties, but that is the Weaver's
        # multiple-appearance marker, so it merges the fields instead
        new_name = remove_multiple_appearance_indicator(new_name)
        # Only worth doing if the replacement is itself a name we could use;
        # a field named "  " normalizes to "_", which helps nobody
        if not field_name_is_usable(new_name):
            continue
        variable = variable_for(new_name)
        if not variable or variable in taken:
            # Renaming would put this field on top of another one
            continue
        taken.add(variable)
        renames.append((old_name, new_name))
    return renames


def merged_field_names(fields: Iterable[DAField]) -> List[str]:
    """The raw PDF field names that normalization collapsed onto each other.

    Args:
        fields (Iterable[DAField]): the fields read from the uploaded PDF.

    Returns:
        List[str]: every raw name belonging to a field that more than one
        differently-named PDF field merged into.
    """
    names = []
    for field in fields:
        distinct = {
            remove_multiple_appearance_indicator(varname(raw_name))
            for raw_name in getattr(field, "raw_field_names", [])
        }
        if len(distinct) > 1:
            names.extend(field.raw_field_names)
    return names


MERGED_FIELD_HELP = (
    "Two or more fields in this PDF were given the same name when it was "
    "normalized, so they will all be filled with the same answer. If they are "
    "meant to hold different answers, give each one its own name."
)


def rename_field_screen_fields(
    pdf_field_names: Sequence[str],
    merged_names: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    """Build the "Rename fields" screen for a PDF's existing field names.

    The answers are keyed by position rather than by field name. A field named
    `form1[0].#pageSet[0].Page1[0].TextField4[1]` cannot appear inside a
    Docassemble variable name -- the `#`, the quotes and the nested brackets
    make `rename_fields['...']` unparseable, and the screen fails to load.

    Fields that normalization merged together come first, since they are the
    ones most likely to need a new name.

    Args:
        pdf_field_names (Sequence[str]): the field names currently in the PDF.
        merged_names (Iterable[str]): names that ended up sharing a variable
            with another field, from `merged_field_names`.

    Returns:
        List[Dict[str, Any]]: a Docassemble `fields` list.
    """
    merged = set(merged_names)
    entries = []
    for index, name in enumerate(pdf_field_names):
        entry: Dict[str, Any] = {
            "label": name,
            "field": f"rename_fields[{index}]",
            "default": name,
            "label above field": True,
            "required": False,
        }
        if name in merged:
            entry["help"] = MERGED_FIELD_HELP
        entries.append(entry)
    # Stable partition: merged first, everything else in its original order
    return [entry for entry in entries if "help" in entry] + [
        entry for entry in entries if "help" not in entry
    ]


def pdf_rename_mapping(
    pdf_field_names: Sequence[str], answers: Mapping[int, str]
) -> Dict[str, str]:
    """Turn the "Rename fields" answers back into `{old name: new name}`.

    Args:
        pdf_field_names (Sequence[str]): the field names currently in the PDF,
            in the same order they were shown on the screen.
        answers (Mapping[int, str]): what the user typed, keyed by position.

    Returns:
        Dict[str, str]: the renames to apply, leaving out anything blank or
        unchanged so no field is needlessly rewritten.
    """
    renames = {}
    for index, old_name in enumerate(pdf_field_names):
        new_name = str(answers.get(index, "") or "").strip()
        if new_name and new_name != old_name:
            renames[old_name] = new_name
    return renames


def get_pdf_variable_name_matches(document: Union[DAFile, str]) -> Set[Tuple[str, str]]:
    """
    Identify any variable names that look like they are intended to be for a PDF
    in a DOCX template.
    """
    fields = get_docx_variables(
        docx_template_text(
            document.path() if isinstance(document, DAFile) else document
        )
    )
    res = set()
    for field in fields:
        # See if the docx fields would change at all if they were actually in a PDF.
        # This means that the author may have been following the PDF labeling tutorials
        try:
            possible_new_field = map_raw_to_final_display(field, document_type="pdf")
            if possible_new_field != field:
                res.add((field, possible_new_field))
        except ParsingException:
            # ParsingExceptions are fine, because we aren't really parsing a PDF
            pass
    return res


def reflect_fields(
    pdf_field_tuples: List[Tuple], image_placeholder: Optional[DAFile] = None
) -> List[Dict[str, Any]]:
    """Return a mapping between the field names and either the same name, or "yes"
    if the field is a checkbox value, in order to visually capture the location of
    labeled fields on the PDF."""
    mapping: List[Dict[str, Any]] = []
    for field in pdf_field_tuples:
        if field[4] == "/Btn":
            export_val = field[5] if len(field) >= 6 else ""
            if str(export_val).lower() in ["yes", "on", "true", ""]:
                mapping.append({field[0]: "Yes"})
            else:
                if field[0] not in [
                    next(iter(field_val.keys())) for field_val in mapping
                ]:
                    mapping.append({field[0]: export_val})
        elif field[4] == "/Sig" and image_placeholder:
            mapping.append({field[0]: image_placeholder})
        else:
            mapping.append({field[0]: field[0]})
    return mapping


def is_url(url: str) -> bool:
    """
    Returns True if and only if the input string is in the format of a valid URL
    """
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except ValueError:
        return False


############################
# Create a Docassemble .zip package
############################


def create_package_zip(
    pkgname: str,
    info: dict,
    author_info: dict,
    folders_and_files: dict,
    fileobj: Optional[DAFile] = None,
) -> DAFile:
    """
    Given a dictionary of lists, with the keys representing folders and the values
    representing a list of DAFiles, create a Python package with Docassemble conventions.
    info: (created by DAInterview.package_info())
      license
      author_name
      readme
      description
      url
      version
      dependencies
      // interview_files replaced with folders_and_files
      // template_files
      // module_files
      // static_files
    author_info:
      author name and email
    folders_and_files:
      questions->list of DAFiles/DAFile-like objects
      templates
      modules
      static
      sources

    Structure of a docassemble package:
    + docassemble-PKGNAME/
        LICENSE
        MANIFEST.in
        README.md
        setup.cfg
        setup.py
        +-------docassemble
            __init__.py
            +------PKGNAME
                __init__.py
                SOME_MODULE.py
                +------data
                    +------questions
                        README.md
                    +------sources
                        README.md
                    +------static
                        README.md
                    +------templates
                        README.md
    """
    pkgname = space_to_underscore(pkgname)
    if fileobj:
        zip_download = fileobj
    else:
        zip_download = DAFile()
    pkg_path_prefix = "docassemble-" + pkgname
    pkg_path_init_prefix = os.path.join(pkg_path_prefix, "docassemble")
    pkg_path_deep_prefix = os.path.join(pkg_path_init_prefix, pkgname)
    pkg_path_data_prefix = os.path.join(pkg_path_deep_prefix, "data")
    pkg_path_questions_prefix = os.path.join(pkg_path_data_prefix, "questions")
    pkg_path_sources_prefix = os.path.join(pkg_path_data_prefix, "sources")
    pkg_path_static_prefix = os.path.join(pkg_path_data_prefix, "static")
    pkg_path_templates_prefix = os.path.join(pkg_path_data_prefix, "templates")

    zip_download.initialize(filename="docassemble-" + pkgname + ".zip")
    zip_obj = zipfile.ZipFile(zip_download.path(), "w")

    dependencies = ",".join(["'" + dep + "'" for dep in info["dependencies"]])

    initpy = """\
try:
    __import__('pkg_resources').declare_namespace(__name__)
except ImportError:
    __path__ = __import__('pkgutil').extend_path(__path__, __name__)
"""
    licensetext = str(info["license"])
    if re.search(r"MIT License", licensetext):
        licensetext += (
            "\n\nCopyright (c) "
            + str(datetime.datetime.now().year)
            + " "
            + str(info.get("author_name", ""))
            + """
Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
        )
    if info["readme"] and re.search(r"[A-Za-z]", info["readme"]):
        readme = str(info["readme"])
    else:
        readme = (
            "# docassemble."
            + str(pkgname)
            + "\n\n"
            + info["description"]
            + "\n\n## Author\n\n"
            + author_info["author name and email"]
            + "\n\n"
        )
    manifestin = """\
include README.md
"""
    setupcfg = """\
[metadata]
description_file = README.md
"""
    setuppy = """\
import os
import sys
from setuptools import setup, find_packages
from fnmatch import fnmatchcase
from distutils.util import convert_path
standard_exclude = ('*.pyc', '*~', '.*', '*.bak', '*.swp*')
standard_exclude_directories = ('.*', 'CVS', '_darcs', './build', './dist', 'EGG-INFO', '*.egg-info')
def find_package_data(where='.', package='', exclude=standard_exclude, exclude_directories=standard_exclude_directories):
    out = {}
    stack = [(convert_path(where), '', package)]
    while stack:
        where, prefix, package = stack.pop(0)
        for name in sorted(os.listdir(where)):
            fn = os.path.join(where, name)
            if os.path.isdir(fn):
                bad_name = False
                for pattern in exclude_directories:
                    if (fnmatchcase(name, pattern)
                        or fn.lower() == pattern.lower()):
                        bad_name = True
                        break
                if bad_name:
                    continue
                if os.path.isfile(os.path.join(fn, '__init__.py')):
                    if not package:
                        new_package = name
                    else:
                        new_package = package + '.' + name
                        stack.append((fn, '', new_package))
                else:
                    stack.append((fn, prefix + name + '/', package))
            else:
                bad_name = False
                for pattern in exclude:
                    if (fnmatchcase(name, pattern)
                        or fn.lower() == pattern.lower()):
                        bad_name = True
                        break
                if bad_name:
                    continue
                out.setdefault(package, []).append(prefix+name)
    return out
"""
    setuppy += (
        "setup(name='docassemble."
        + str(pkgname)
        + "',\n"
        + """\
      version="""
        + repr(info.get("version", ""))
        + """,
      description=("""
        + repr(info.get("description", ""))
        + """),
      long_description="""
        + repr(readme)
        + """,
      long_description_content_type='text/markdown',
      author="""
        + repr(info.get("author_name", ""))
        + """,
      author_email="""
        + repr(info.get("author_email", ""))
        + """,
      license="""
        + repr(info.get("license", ""))
        + """,
      url="""
        + repr(info["url"] if info["url"] else "https://docassemble.org")
        + """,
      packages=find_packages(),
      namespace_packages=['docassemble'],
      install_requires=["""
        + dependencies
        + """],
      zip_safe=False,
      package_data=find_package_data(where='docassemble/"""
        + str(pkgname)
        + """/', package='docassemble."""
        + str(pkgname)
        + """'),
     )
"""
    )
    templatereadme = """\
# Template directory
If you want to use templates for document assembly, put them in this directory.
"""
    staticreadme = """\
# Static file directory
If you want to make files available in the web app, put them in
this directory.
"""
    sourcesreadme = """\
# Sources directory
This directory is used to store word translation files,
machine learning training files, and other source files.
"""
    templatesreadme = """\
# Template directory
This directory is used to store templates.
"""

    # Use ZipInfo's fixed epoch for generated text and copied files alike.
    # Wall-clock time and temporary file mtimes would change every download.
    def write_text(directory: str, filename: str, text: str) -> None:
        zip_obj.writestr(zipfile.ZipInfo(os.path.join(directory, filename)), text)

    write_text(pkg_path_prefix, "LICENSE", licensetext)
    write_text(pkg_path_prefix, "MANIFEST.in", manifestin)
    write_text(pkg_path_prefix, "README.md", readme)
    write_text(pkg_path_prefix, "setup.cfg", setupcfg)
    write_text(pkg_path_prefix, "setup.py", setuppy)
    write_text(pkg_path_init_prefix, "__init__.py", initpy)
    write_text(
        pkg_path_deep_prefix,
        "__init__.py",
        "__version__ = " + repr(info.get("version", "")) + "\n",
    )
    write_text(pkg_path_questions_prefix, "README.md", templatereadme)
    write_text(pkg_path_sources_prefix, "README.md", sourcesreadme)
    write_text(pkg_path_static_prefix, "README.md", staticreadme)
    write_text(pkg_path_templates_prefix, "README.md", templatesreadme)

    for section, directory in (
        ("modules", pkg_path_deep_prefix),
        ("templates", pkg_path_templates_prefix),
        ("sources", pkg_path_sources_prefix),
        ("static", pkg_path_static_prefix),
        ("questions", pkg_path_questions_prefix),
    ):
        for file in folders_and_files.get(section, []):
            try:
                path = file.path()
                entry = zipfile.ZipInfo.from_file(
                    path,
                    os.path.join(directory, file.filename),
                    strict_timestamps=False,
                )
                entry.date_time = (1980, 1, 1, 0, 0, 0)
                with open(path, "rb") as src, zip_obj.open(entry, "w") as dest:
                    shutil.copyfileobj(src, dest)
            except Exception:
                log("Unable to add file " + repr(file))

    zip_obj.close()
    zip_download.commit()
    return zip_download


def _ensure_current_question_package(package_name: str = "ALWeaver") -> None:
    # DAStaticFile.init expects this_thread.current_question.package even outside
    # interview runtime; synthesize it for direct Python entry points.
    try:
        current_question = docassemble.base.functions.this_thread.current_question
    except Exception:
        return
    if not current_question:
        docassemble.base.functions.this_thread.current_question = type("", (), {})()
    docassemble.base.functions.this_thread.current_question.package = package_name


class _LocalDAStaticFile(DAStaticFile):
    def init(self, *pargs, **kwargs):
        if "full_path" in kwargs:
            full_path = kwargs["full_path"]
            self.full_path = str(full_path)
            filename = os.path.basename(self.full_path)
            extension = os.path.splitext(filename)[1][1:]
            kwargs.setdefault("filename", filename)
            kwargs.setdefault("extension", extension)
            if extension.lower() == "pdf":
                kwargs.setdefault("mimetype", "application/pdf")
            elif extension.lower() == "docx":
                kwargs.setdefault(
                    "mimetype",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
        super().init(*pargs, **kwargs)

    def path(self):
        return self.full_path


def _make_static_file_from_path(
    path: str, filename: Optional[str] = None
) -> DAStaticFile:
    if filename:
        return _LocalDAStaticFile(full_path=path, filename=os.path.basename(filename))
    return _LocalDAStaticFile(full_path=path)


def _apply_title_to_interview(
    interview: DAInterview, title: str, short_title_length: Optional[int] = None
) -> None:
    """Name the interview `title`, as auto assignment does for a given title."""
    interview.title = title
    interview.short_title = title[:short_title_length]
    interview.short_filename_with_spaces = title
    interview.short_filename = space_to_underscore(varname(title))


def _apply_exact_name_to_interview(interview: DAInterview, exact_name: str) -> None:
    exact_base = os.path.splitext(os.path.basename(str(exact_name or "").strip()))[
        0
    ].strip()
    if not exact_base:
        return
    _apply_title_to_interview(
        interview, title_from_filename(exact_base), short_title_length=25
    )


def _resolve_template_path(template_ref: str) -> str:
    """
    Resolve the path to a template file using docassemble's path_and_mimetype.
    This works correctly in both Playground and installed package contexts.
    """
    if os.path.isabs(template_ref) and os.path.exists(template_ref):
        return template_ref

    template_name = (
        template_ref.split(":", 1)[1] if ":" in template_ref else template_ref
    )
    file_path = None
    try:
        if ":" in template_ref:
            # Format: package_name:template_name
            package_name, template_name = template_ref.split(":", 1)
            file_path, _ = path_and_mimetype(
                f"{package_name}:data/templates/{template_name}"
            )
        else:
            file_path, _ = path_and_mimetype(f"data/templates/{template_name}")
    except Exception:
        file_path = None

    if file_path and os.path.exists(file_path):
        return file_path

    local_path = os.path.join(
        os.path.dirname(__file__), "data", "templates", template_name
    )
    if os.path.exists(local_path):
        return local_path
    raise FileNotFoundError(f"Could not resolve template path for: {template_ref}")


def _field_type_from_definition(field_def: FieldDefinition) -> Optional[str]:
    raw = (
        field_def.get("datatype")
        or field_def.get("field_type")
        or field_def.get("input type")
        or field_def.get("input_type")
    )
    if not raw:
        return None
    if isinstance(raw, DADataType):
        raw = raw.value
    raw_normalized = str(raw).strip().lower()
    if raw_normalized in ["skip", "skip this field", "skip_this_field"]:
        return "skip this field"
    if raw_normalized == "code":
        return "code"
    if raw_normalized == "radio":
        return "multiple choice radio"
    if raw_normalized == "checkboxes":
        return "multiple choice checkboxes"
    if raw_normalized == "dropdown":
        return "multiple choice dropdown"
    if raw_normalized == "combobox":
        return "multiple choice combobox"
    return raw if isinstance(raw, str) else str(raw)


def _coerce_optional_int(value: object) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped == "":
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _apply_field_definition(field: DAField, field_def: FieldDefinition) -> None:
    field_type = _field_type_from_definition(field_def)
    if field_def.get("label") is not None:
        field.label = field_def.get("label")
        field.has_label = True
    if field_type:
        field.field_type = field_type
    raw_maxlength = field_def.get("maxlength")
    maxlength = _coerce_optional_int(raw_maxlength)
    if maxlength is not None:
        field.maxlength = maxlength
    if field_def.get("choices") is not None:
        field.choices = "\n".join(field_def.get("choices") or [])
    if field_def.get("min") is not None:
        field.range_min = field_def.get("min")
    if field_def.get("max") is not None:
        field.range_max = field_def.get("max")
    if field_def.get("step") is not None:
        field.range_step = field_def.get("step")
    if field_def.get("required") is False:
        field.is_optional = True
    if field_def.get("required") is True:
        field.is_optional = False
    if field_def.get("default") is not None:
        field.default = field_def.get("default")
    if field_type == "code":
        code_value = field_def.get("value", field_def.get("code"))
        if code_value is not None:
            field.code = code_value
    if field_type == "skip this field":
        if field_def.get("value") is not None:
            field.value = field_def.get("value")


def _field_matches_name(field: DAField, field_name: str) -> bool:
    if field_name == field.get_settable_var():
        return True
    if field_name == field.final_display_var:
        return True
    if field_name == field.variable:
        return True
    if hasattr(field, "raw_field_names") and field_name in field.raw_field_names:
        return True
    return False


def _ensure_field_in_interview(
    interview: DAInterview, field_name: str
) -> Tuple[DAField, bool]:
    for field in interview.all_fields:
        if _field_matches_name(field, field_name):
            return field, False
    new_field = interview.all_fields.appendObject()
    new_field.source_document_type = "docx"
    new_field.raw_field_names = [field_name]
    new_field.variable = field_name
    new_field.final_display_var = field_name
    new_field.has_label = True
    new_field.variable_name_guess = field_name.replace("_", " ").capitalize()
    new_field.field_type_guess = "text"
    new_field.field_type = "text"
    new_field.group = DAFieldGroup.CUSTOM
    new_field.label = new_field.variable_name_guess
    return new_field, True


def _apply_field_definitions_to_interview(
    interview: DAInterview, field_definitions: Optional[List[FieldDefinition]]
) -> bool:
    if not field_definitions:
        return False
    added_fields = False
    for field_def in field_definitions:
        field_name = field_def.get("field")
        if not field_name:
            continue
        field, created = _ensure_field_in_interview(interview, field_name)
        if created:
            added_fields = True
        _apply_field_definition(field, field_def)
        if field.final_display_var == "trial_court_circuit":
            field.group = DAFieldGroup.CUSTOM
    interview.all_fields.gathered = True
    return added_fields


def _normalize_screen_field(field_entry: FieldDefinition) -> Dict[str, Any]:
    if "field" in field_entry:
        return dict(field_entry)
    if len(field_entry) == 1:
        label, field_name = next(iter(field_entry.items()))
        return {"label": label, "field": field_name}
    return dict(field_entry)


def _as_field_definition(value: Mapping[str, Any]) -> Field:
    """Filter an arbitrary mapping down to keys/types allowed by the Field TypedDict."""
    out: Field = {}
    if "label" in value and (value["label"] is None or isinstance(value["label"], str)):
        out["label"] = value["label"]
    if "field" in value and (value["field"] is None or isinstance(value["field"], str)):
        out["field"] = value["field"]
    if "datatype" in value:
        out["datatype"] = value["datatype"]  # validated downstream
    if "field_type" in value:
        out["field_type"] = value["field_type"]  # validated downstream
    if "input_type" in value:
        out["input_type"] = value["input_type"]  # validated downstream
    if "input type" in value:
        out["input type"] = value["input type"]  # validated downstream
    if "default" in value:
        out["default"] = value["default"]
    if "value" in value:
        out["value"] = value["value"]
    if "code" in value:
        out["code"] = value["code"]
    if "maxlength" in value:
        out["maxlength"] = _coerce_optional_int(value["maxlength"])
    if "choices" in value and (
        value["choices"] is None or isinstance(value["choices"], (list, tuple))
    ):
        out["choices"] = value["choices"]
    if "min" in value:
        out["min"] = value["min"]
    if "max" in value:
        out["max"] = value["max"]
    if "step" in value:
        out["step"] = value["step"]
    if "required" in value and (
        value["required"] is None or isinstance(value["required"], bool)
    ):
        out["required"] = value["required"]
    return out


def _get_continue_button_field(screen: Screen) -> Optional[str]:
    raw = (
        screen.get("continue_button_field") or screen.get("continue button field") or ""
    )
    return raw.strip() or None


def _merge_field_definitions_into_screens(
    screen_definitions: List[Screen],
    field_definitions: Optional[List[FieldDefinition]] = None,
) -> List[Screen]:
    definitions_by_field: Dict[str, FieldDefinition] = {}
    for field_def in field_definitions or []:
        field_name = field_def.get("field")
        if field_name:
            definitions_by_field[field_name] = field_def

    merged_screens: List[Screen] = []
    for screen in screen_definitions or []:
        merged_screen: Dict[str, Any] = dict(screen)
        continue_button_field = _get_continue_button_field(screen)
        if continue_button_field:
            merged_screen["continue button field"] = continue_button_field
        merged_fields: List[FieldDefinition] = []
        for field_entry in screen.get("fields", []) or []:
            normalized = _normalize_screen_field(field_entry)
            field_name = normalized.get("field")
            if not isinstance(field_name, str) or not field_name:
                continue
            base_def = definitions_by_field.get(field_name)
            base: Dict[str, Any] = {}
            # FieldDefinition allows a legacy {Label: "var"} mapping; ignore it here.
            if isinstance(base_def, dict) and "field" in base_def:
                base = dict(base_def)
            base.update(normalized)
            merged = _as_field_definition(base)
            field_type = _field_type_from_definition(merged)
            if field_type in ["skip this field", "code"]:
                continue
            merged_fields.append(merged)
        merged_screen["fields"] = merged_fields
        merged_screens.append(cast(Screen, merged_screen))
    return merged_screens


def _metadata_defaults_for_lint(interview: DAInterview) -> Dict[str, str]:
    state_value = str(getattr(interview, "state", "") or "").strip().upper()
    country_value = (
        str(getattr(interview, "default_country_code", "US") or "US").strip().upper()
    )
    jurisdiction_value = str(getattr(interview, "jurisdiction", "") or "").strip()
    if not jurisdiction_value:
        if country_value == "US" and state_value:
            jurisdiction_value = f"NAM-US-US+{state_value}"
        elif country_value:
            jurisdiction_value = f"NAM-{country_value}"
        else:
            jurisdiction_value = "NAM-US"

    landing_page_url_value = str(
        getattr(interview, "landing_page_url", "") or ""
    ).strip()
    if not landing_page_url_value:
        original_form_url = str(getattr(interview, "original_form", "") or "").strip()
        if original_form_url.startswith(("http://", "https://")):
            landing_page_url_value = original_form_url
        else:
            landing_page_url_value = "https://courtformsonline.org/"

    return {
        "jurisdiction": jurisdiction_value,
        "landing_page_url": landing_page_url_value,
        "default_topic": "CO-00-00-00-00",
    }


def _screen_heading(screen: Union["DAQuestion", "DAField"]) -> str:
    if isinstance(screen, DAQuestion):
        return str(getattr(screen, "question_text", "") or "").strip()
    try:
        return str(screen.variable)
    except Exception:
        return ""


def _deterministic_section_id_for_screen(
    screen: Union["DAQuestion", "DAField"], trigger: str
) -> str:
    heading = _screen_heading(screen).lower()
    trigger_l = (trigger or "").lower()
    text = f"{heading} {trigger_l}".strip()
    if "signature" in text or trigger_l.endswith(".signature") or "sign" in heading:
        return "sign_and_submit"
    if "serve" in text or "service" in text or "notice" in text:
        return "service_and_notice"
    if (
        "plaintiff" in text
        or "defendant" in text
        or "attorney" in text
        or "party" in text
        or "users.gather()" in trigger_l
    ):
        return "people"
    if "name" in text or "address" in text or "phone" in text or "email" in text:
        return "about_you"
    return "case_details"


def _section_label(section_id: str) -> str:
    labels = {
        "about_you": "About You",
        "people": "People",
        "case_details": "Case Details",
        "service_and_notice": "Service and Notice",
        "sign_and_submit": "Sign and Submit",
    }
    return labels.get(section_id, fix_id(section_id).title())


def _normalize_section_id(value: str, fallback: str = "section") -> str:
    normalized = varname(str(value or "")).lower().strip("_")
    return normalized or fallback


def _sections_from_frontend(interview: DAInterview) -> List[Dict[str, str]]:
    if not bool(getattr(interview, "enable_navigation", False)):
        return []
    raw_sections = getattr(interview, "sections", None)
    if not raw_sections:
        return []
    output: List[Dict[str, str]] = []
    seen_ids: Set[str] = set()
    for idx, item in enumerate(raw_sections):
        key = str(getattr(item, "key", "") or "").strip()
        label = str(getattr(item, "value", "") or "").strip()
        if not key and isinstance(item, dict):
            key = str(item.get("key", "")).strip()
            label = str(item.get("value", "")).strip()
        section_id = _normalize_section_id(key, fallback=f"section_{idx + 1}")
        section_label = label or _section_label(section_id)
        if section_id in seen_ids:
            continue
        seen_ids.add(section_id)
        output.append({"id": section_id, "label": section_label})
    return output


def _llm_refine_section_catalog(
    screen_summaries: Sequence[str], base_sections: Sequence[Dict[str, str]]
) -> Optional[List[Dict[str, str]]]:
    llms = _load_llms_module()
    if not llms or not screen_summaries or not base_sections:
        return None
    prompt = _prompt_str(
        "navigation_sections_catalog_system_prompt",
        (
            "Improve the section list used for interview navigation. "
            "Return JSON with key `sections`: array of objects with `id` and `label`. "
            "Keep 3 to 8 sections, use concise plain-language labels, and keep legal flow order."
        ),
    )
    user_message = (
        "Current sections:\n"
        + json.dumps(list(base_sections), ensure_ascii=True)
        + "\n\nScreens:\n"
        + "\n".join(screen_summaries)
    )
    try:
        rewritten = llms.chat_completion(
            system_message=prompt,
            user_message=user_message,
            json_mode=True,
            model=_configured_llm_model(),
        )
        if not isinstance(rewritten, dict):
            return None
        candidate = rewritten.get("sections")
        if not isinstance(candidate, list):
            return None
        cleaned: List[Dict[str, str]] = []
        seen_ids: Set[str] = set()
        for idx, item in enumerate(candidate):
            if not isinstance(item, dict):
                continue
            section_id = _normalize_section_id(
                str(item.get("id", "") or ""), fallback=f"section_{idx + 1}"
            )
            if section_id in seen_ids:
                continue
            seen_ids.add(section_id)
            label = str(item.get("label", "") or "").strip() or _section_label(
                section_id
            )
            cleaned.append({"id": section_id, "label": label})
        if 3 <= len(cleaned) <= 8:
            return cleaned
        return None
    except Exception:
        return None


def _llm_refine_section_ids(
    screen_summaries: Sequence[str],
    section_ids: Sequence[str],
    deterministic: Sequence[str],
) -> Optional[List[str]]:
    llms = _load_llms_module()
    if not llms or not screen_summaries:
        return None
    allowed = sorted(set(section_ids))
    prompt = _prompt_str(
        "navigation_sections_system_prompt",
        (
            "Assign each screen to one section id to improve navigation. "
            "Return JSON with key `section_ids` as an array of ids with exactly one id per screen. "
            "Use only allowed ids and keep legal flow logical."
        ),
    )
    user_message = (
        "Allowed section ids:\n- "
        + "\n- ".join(allowed)
        + "\n\nScreens with deterministic section:\n"
        + "\n".join(screen_summaries)
        + "\n\nCurrent deterministic section_ids:\n"
        + json.dumps(list(deterministic))
    )
    try:
        rewritten = llms.chat_completion(
            system_message=prompt,
            user_message=user_message,
            json_mode=True,
            model=_configured_llm_model(),
        )
        if not isinstance(rewritten, dict):
            return None
        candidate = rewritten.get("section_ids")
        if not isinstance(candidate, list) or len(candidate) != len(deterministic):
            return None
        cleaned = [str(item) for item in candidate]
        if any(item not in allowed for item in cleaned):
            return None
        return cleaned
    except Exception:
        return None


def _navigation_sections_and_assignments(
    interview: DAInterview,
    screens: Sequence[Union["DAQuestion", "DAField"]],
    trigger_lines: Sequence[str],
) -> Tuple[List[Dict[str, str]], List[str]]:
    if (
        hasattr(interview, "enable_navigation")
        and getattr(interview, "enable_navigation") is False
    ):
        return [], ["" for _ in screens]

    deterministic_ids = [
        _deterministic_section_id_for_screen(
            screen, trigger_lines[idx] if idx < len(trigger_lines) else ""
        )
        for idx, screen in enumerate(screens)
    ]
    deterministic_ids = [item if item else "case_details" for item in deterministic_ids]

    summaries = [
        f"{idx}. title={_screen_heading(screen)!r}; trigger={trigger_lines[idx] if idx < len(trigger_lines) else ''!r}; section={deterministic_ids[idx]}"
        for idx, screen in enumerate(screens)
    ]

    frontend_sections = _sections_from_frontend(interview)
    if frontend_sections:
        section_catalog = frontend_sections
    else:
        ordered_base_ids: List[str] = []
        for section_id in deterministic_ids:
            if section_id not in ordered_base_ids:
                ordered_base_ids.append(section_id)
        section_catalog = [
            {"id": section_id, "label": _section_label(section_id)}
            for section_id in ordered_base_ids
        ]

    llm_enabled = bool(getattr(interview, "use_llm_assist", False))
    if llm_enabled:
        refined_catalog = _llm_refine_section_catalog(summaries, section_catalog)
        if refined_catalog:
            section_catalog = refined_catalog

    allowed_ids = [section["id"] for section in section_catalog]
    if not allowed_ids:
        allowed_ids = ["case_details"]
        section_catalog = [{"id": "case_details", "label": "Case Details"}]
    fallback_section_id = (
        "case_details" if "case_details" in allowed_ids else allowed_ids[0]
    )
    seeded_ids = [
        section_id if section_id in allowed_ids else fallback_section_id
        for section_id in deterministic_ids
    ]
    llm_ids: Optional[List[str]] = None
    if llm_enabled:
        llm_ids = _llm_refine_section_ids(
            screen_summaries=summaries,
            section_ids=allowed_ids,
            deterministic=seeded_ids,
        )
    assigned = llm_ids or seeded_ids

    # Collapse rapid jitter to avoid noisy section changes.
    smoothed: List[str] = []
    for idx, section_id in enumerate(assigned):
        if idx > 0 and idx < len(assigned) - 1:
            if assigned[idx - 1] == assigned[idx + 1] != section_id:
                smoothed.append(assigned[idx - 1])
                continue
        smoothed.append(section_id)

    # Keep section flow forward-moving for cleaner navigation.
    canonical_order = {
        "about_you": 0,
        "people": 1,
        "case_details": 2,
        "service_and_notice": 3,
        "sign_and_submit": 4,
    }
    monotonic: List[str] = []
    highest_rank = -1
    for section_id in smoothed:
        rank = canonical_order.get(section_id, highest_rank if highest_rank >= 0 else 0)
        if rank < highest_rank:
            # Prevent jumping backwards to earlier sections.
            kept = next(
                (
                    sid
                    for sid, sid_rank in canonical_order.items()
                    if sid_rank == highest_rank
                ),
                section_id,
            )
            monotonic.append(kept)
        else:
            monotonic.append(section_id)
            highest_rank = rank

    sections = list(section_catalog)
    return sections, monotonic


def _ensure_question_block_ids(yaml_text: str) -> str:
    """Add deterministic ids to question blocks that are missing an id."""
    docs = re.split(r"(?m)^---\s*$", yaml_text)
    updated_docs: List[str] = []
    generated_counter = 1

    for raw_doc in docs:
        doc_text = raw_doc
        if not doc_text.strip():
            updated_docs.append(doc_text)
            continue
        has_top_level_id = re.search(r"(?m)^id:\s*", doc_text) is not None
        has_question = re.search(r"(?m)^question:\s*", doc_text) is not None
        if not has_top_level_id and has_question:
            title = ""
            question_match = re.search(r"(?m)^question:\s*(.*)$", doc_text)
            if question_match:
                first_value = (question_match.group(1) or "").strip()
                if first_value and not first_value.startswith(("|", ">")):
                    title = first_value
                else:
                    after = doc_text[question_match.end() :]
                    for line in after.splitlines():
                        if not line.strip():
                            continue
                        if line.startswith((" ", "\t")):
                            stripped = line.strip()
                            if stripped and not stripped.startswith("#"):
                                title = stripped
                                break
                        else:
                            break
            title = title or f"auto generated screen {generated_counter}"
            generated_counter += 1
            id_line = f"id: {fix_id(title)}\n"
            # Insert before the first top-level key when possible.
            first_key = re.search(r"(?m)^[A-Za-z_][A-Za-z0-9_ ]*:\s*", doc_text)
            if first_key:
                doc_text = (
                    doc_text[: first_key.start()]
                    + id_line
                    + doc_text[first_key.start() :]
                )
            else:
                doc_text = id_line + doc_text
        updated_docs.append(doc_text)

    return "---\n".join(updated_docs)


def _ensure_unique_question_ids(yaml_text: str) -> str:
    """Ensure top-level `id:` values are unique by appending a numeric suffix."""
    lines = yaml_text.splitlines()
    seen: Dict[str, int] = {}
    in_metadata = False

    for idx, line in enumerate(lines):
        if line.strip() == "metadata:":
            in_metadata = True
            continue
        if in_metadata and line.strip() == "---":
            in_metadata = False
            continue
        if in_metadata:
            continue
        if not line.startswith("id: "):
            continue
        raw_id = line[4:].strip()
        if not raw_id:
            continue
        count = seen.get(raw_id, 0) + 1
        seen[raw_id] = count
        if count > 1:
            lines[idx] = f"id: {raw_id} {count}"
    output = "\n".join(lines)
    return output + ("\n" if yaml_text.endswith("\n") else "")


def _ensure_required_metadata_values(yaml_text: str, interview: DAInterview) -> str:
    """Ensure required metadata fields are present and non-empty for lint."""
    defaults = _metadata_defaults_for_lint(interview)
    lines = yaml_text.splitlines()
    metadata_start = None
    for idx, line in enumerate(lines):
        if line.strip() == "metadata:":
            metadata_start = idx
            break
    if metadata_start is None:
        return yaml_text
    metadata_end = len(lines)
    for idx in range(metadata_start + 1, len(lines)):
        if lines[idx].strip() == "---" and not lines[idx].startswith(" "):
            metadata_end = idx
            break

    block = lines[metadata_start:metadata_end]
    block_text = "\n".join(block)

    # Ensure a non-empty jurisdiction scalar.
    if re.search(r"(?m)^\s{2}jurisdiction:\s*(\"\"|''|\s*)$", block_text):
        block_text = re.sub(
            r"(?m)^\s{2}jurisdiction:\s*(?:\"\"|''|\s*)$",
            f'  jurisdiction: "{escape_double_quoted_yaml(defaults["jurisdiction"])}"',
            block_text,
            count=1,
        )
    elif re.search(r"(?m)^\s{2}jurisdiction:\s*", block_text) is None:
        block_text += (
            f'\n  jurisdiction: "{escape_double_quoted_yaml(defaults["jurisdiction"])}"'
        )

    # Ensure a non-empty landing_page_url scalar.
    landing_scalar_missing = re.search(
        r"(?m)^\s{2}landing_page_url:\s*(\"\"|''|\s*)$", block_text
    )
    if landing_scalar_missing:
        block_text = re.sub(
            r"(?m)^\s{2}landing_page_url:\s*(?:\"\"|''|\s*)$",
            f'  landing_page_url: "{escape_double_quoted_yaml(defaults["landing_page_url"])}"',
            block_text,
            count=1,
        )
    elif re.search(r"(?m)^\s{2}landing_page_url:\s*", block_text) is None:
        block_text += f'\n  landing_page_url: "{escape_double_quoted_yaml(defaults["landing_page_url"])}"'

    # Ensure LIST_topics exists and has at least one value.
    list_topics_inline_empty = re.search(
        r"(?m)^\s{2}LIST_topics:\s*(\[\s*\]|\"\"|''|\s*)$", block_text
    )
    if list_topics_inline_empty:
        block_text = re.sub(
            r"(?m)^\s{2}LIST_topics:\s*(?:\[\s*\]|\"\"|''|\s*)$",
            f'  LIST_topics:\n    - "{defaults["default_topic"]}"',
            block_text,
            count=1,
        )
    elif re.search(r"(?m)^\s{2}LIST_topics:\s*$", block_text):
        list_topics_match = re.search(
            r"(?ms)^  LIST_topics:\s*\n((?:    .*\n?)*)", block_text
        )
        list_topics_body = list_topics_match.group(1) if list_topics_match else ""
        has_list_item = re.search(r"(?m)^    -\s+\S", list_topics_body) is not None
        if not has_list_item:
            block_text = re.sub(
                r"(?m)^  LIST_topics:\s*$",
                f'  LIST_topics:\n    - "{defaults["default_topic"]}"',
                block_text,
                count=1,
            )
    elif re.search(r"(?m)^\s{2}LIST_topics:\s*", block_text) is None:
        block_text += f'\n  LIST_topics:\n    - "{defaults["default_topic"]}"'

    new_lines = lines[:metadata_start] + block_text.splitlines() + lines[metadata_end:]
    return "\n".join(new_lines) + ("\n" if yaml_text.endswith("\n") else "")


def _lint_with_aldashboard_interview_linter(
    yaml_text: str,
    include_llm: bool = False,
) -> Optional[Dict[str, Any]]:
    try:
        from docassemble.ALDashboard.interview_linter import lint_interview_content

        return cast(
            Dict[str, Any],
            lint_interview_content(yaml_text, include_llm=include_llm),
        )
    except Exception as exc:
        log(f"ALDashboard interview linter unavailable for local repair: {exc!r}")
        return None


def _configured_llm_model() -> str:
    """The model every AI drafting stage uses, unless a stage has its own setting."""
    return (
        get_config("assembly line", {}).get("weaver llm model")
        or get_config("open ai", {}).get("model")
        or "gpt-4o-mini"
    )


def _can_reword(text: str) -> bool:
    """Mako in a passage would not survive being reworded."""
    return bool(text.strip()) and not (
        "${" in text or "<%text>" in text or "% if" in text
    )


def _llm_rewrites(
    texts: Sequence[str], instructions: str, user_message: str
) -> Dict[str, str]:
    """One model call that rewrites `texts`, each mapped to its rewrite.

    Args:
        texts (Sequence[str]): the texts the model may rewrite.
        instructions (str): how to rewrite them.
        user_message (str): the texts as sent to the model.

    Returns:
        Dict[str, str]: each text that got a changed rewrite, mapped to it.
    """
    llms = _load_llms_module()
    if not llms or not texts:
        return {}
    try:
        response = llms.chat_completion(
            system_message=instructions
            + "\nReturn JSON with key `rewrites`: a list of objects with keys "
            "`original` (copied exactly) and `rewrite`.",
            user_message=user_message,
            json_mode=True,
            model=_configured_llm_model(),
        )
    except Exception as exc:
        log(f"Plain-language rewrite failed: {exc!r}")
        return {}
    rewrites: Dict[str, str] = {}
    entries = response.get("rewrites") if isinstance(response, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        original = str(entry.get("original", "") or "")
        rewrite = str(entry.get("rewrite", "") or "").strip()
        if original in texts and rewrite and rewrite != original:
            rewrites[original] = rewrite
    return rewrites


def _llm_rewrite_for_plain_language(texts: Sequence[str]) -> Dict[str, str]:
    """Rewrite several passages in plain language with one model call.

    This used to make one call per sentence, which was about 7 of the 17 calls
    drafting a single form took.

    Args:
        texts (Sequence[str]): the passages to rewrite.

    Returns:
        Dict[str, str]: each passage that got a usable rewrite, mapped to it.
    """
    texts = [text for text in texts if _can_reword(text)]
    return _llm_rewrites(
        texts,
        "Rewrite each text in plain, respectful language at about 6th-grade "
        "reading level. Preserve legal meaning. Keep similar length.",
        json.dumps(texts),
    )


def _plainer_wording(texts: Sequence[str]) -> Dict[str, str]:
    """Rewrite the AI-written texts that use formal or legalistic words.

    Words come from DAYamlChecker's plain-language table, and are flagged
    even when the form uses them. Only the flagged texts go back to the
    model, in one call, and a rewrite is kept only if it really drops some
    of the flagged words.

    Args:
        texts (Sequence[str]): labels, screen titles, subquestions or passages.

    Returns:
        Dict[str, str]: each text that got a plainer rewrite, mapped to it.
    """
    flagged = flags_by_text([text for text in texts if _can_reword(text)])
    if not flagged:
        return {}
    rewrites = _llm_rewrites(
        list(flagged),
        "Rewrite each text so it does not use the words listed in `avoid`, "
        "using the `suggestions` or other everyday words. Keep the meaning and "
        "keep it about as short. " + PLAIN_LANGUAGE_GUIDANCE,
        json.dumps(
            [
                {
                    "text": text,
                    "avoid": [word for word, _ in flags],
                    "suggestions": {word: alt for word, alt in flags},
                }
                for text, flags in flagged.items()
            ]
        ),
    )
    return {
        original: rewrite
        for original, rewrite in rewrites.items()
        if len(plain_language_flags(rewrite)) < len(flagged[original])
    }


def _slot_text(holder: Any, key: str) -> str:
    """The text in `holder[key]`, or in `holder.key` for an object."""
    if isinstance(holder, Mapping):
        return str(holder.get(key) or "")
    return str(getattr(holder, key, "") or "")


def _reword_plainly(
    slots: Iterable[Tuple[Any, str]], copies: Iterable[Tuple[Any, str]] = ()
) -> None:
    """Replace formal wording in each slot's text, with one model call.

    Args:
        slots (Iterable[Tuple[Any, str]]): `(dict or object, key)` pairs
            holding AI-written text.
        copies (Iterable[Tuple[Any, str]]): other places the same text was
            copied to, which get the same rewrite; nothing else there is sent.
    """
    slots = list(slots)
    plainer = _plainer_wording([_slot_text(holder, key) for holder, key in slots])
    if not plainer:
        return
    for holder, key in [*slots, *copies]:
        text = _slot_text(holder, key)
        if text in plainer:
            if isinstance(holder, MutableMapping):
                holder[key] = plainer[text]
            else:
                setattr(holder, key, plainer[text])


def _apply_plain_language_repairs(yaml_text: str, max_rewrites: int = 8) -> str:
    lint_result = _lint_with_aldashboard_interview_linter(yaml_text, include_llm=True)
    if not lint_result:
        return yaml_text
    findings = lint_result.get("findings", []) or []
    candidates: List[str] = []
    for finding in findings:
        if finding.get("source") != "llm":
            continue
        rule_id = str(finding.get("rule_id", ""))
        if rule_id not in {"tone-and-respect", "plain-language-rewrite-opportunities"}:
            continue
        problematic_text = str(finding.get("problematic_text", "") or "").strip()
        if not problematic_text or len(problematic_text) < 8:
            continue
        if problematic_text not in candidates and problematic_text in yaml_text:
            candidates.append(problematic_text)

    candidates = sorted(candidates, key=len, reverse=True)[:max_rewrites]
    updated = yaml_text
    for original, rewritten in _llm_rewrite_for_plain_language(candidates).items():
        if original in updated:
            updated = updated.replace(original, rewritten, 1)
    return updated


def _tidy_generated_yaml(yaml_text: str) -> str:
    """Clean up the whitespace Mako leaves behind in a rendered interview.

    Mako emits a newline for every control-flow line that isn't backslash-continued,
    which leaves a run of blank lines wherever the template opens with a ``<%doc>``
    or ``<%`` block and again wherever it closes with one.  The result is a file
    that starts and ends with several blank lines, and that can have large blank
    runs between blocks.  None of that changes what Docassemble parses, but it
    makes the generated YAML look unfinished to the person who has to edit it next.

    Applied to the rendered output rather than to ``output.mako`` so that custom
    output templates from other packages get the same treatment.
    """
    lines = yaml_text.replace("\r\n", "\n").split("\n")

    tidied: List[str] = []
    blank_run = 0
    for line in lines:
        if line.strip():
            blank_run = 0
            tidied.append(line)
            continue
        blank_run += 1
        # Keep single blank lines (they are meaningful inside Markdown block
        # scalars) but collapse anything longer.
        if blank_run < 2 and tidied:
            tidied.append("")

    while tidied and not tidied[0].strip():
        tidied.pop(0)
    while tidied and not tidied[-1].strip():
        tidied.pop()

    if not tidied:
        return ""
    if tidied[0].strip() != "---":
        tidied.insert(0, "---")
    return "\n".join(tidied) + "\n"


def _repair_generated_yaml_with_lint(
    yaml_text: str, interview: DAInterview, max_passes: int = 3
) -> str:
    """Generate-then-repair loop using deterministic lint fixes."""
    updated = yaml_text
    # Always enforce ID uniqueness, even when lint is unavailable.
    updated = _ensure_unique_question_ids(updated)
    for _ in range(max_passes):
        lint_result = _lint_with_aldashboard_interview_linter(updated)
        if not lint_result:
            break
        findings = lint_result.get("findings", []) or []
        red_rules = {
            str(finding.get("rule_id"))
            for finding in findings
            if str(finding.get("severity")) == "red"
        }
        if not red_rules:
            break
        before = updated
        if "missing-question-id" in red_rules:
            updated = _ensure_question_block_ids(updated)
        if "missing-metadata-fields" in red_rules:
            updated = _ensure_required_metadata_values(updated, interview)
        updated = _ensure_unique_question_ids(updated)
        if updated == before:
            break
    # Optional readability/tone cleanup as a second try only when lint still fails.
    final_lint = _lint_with_aldashboard_interview_linter(updated)
    has_red_failures = bool(
        final_lint
        and any(
            str(finding.get("severity")) == "red"
            for finding in (final_lint.get("findings", []) or [])
        )
    )
    if has_red_failures:
        updated = _apply_plain_language_repairs(updated)
    updated = _ensure_unique_question_ids(updated)
    return updated


def _render_interview_yaml(
    interview: DAInterview,
    include_download_screen: bool,
    output_mako_choice: str,
    objects: Optional[List[Any]] = None,
    screen_reordered: Optional[List[Any]] = None,
) -> str:
    try:
        from . import __version__
    except ImportError:
        __version__ = "0.0.0"
    from docassemble.base.util import (
        action_button_html,
        currency,
        indent,
        single_paragraph,
        showifdef,
        today,
        url_action,
        word,
        yesno,
    )

    configured_objects, list_completions = _configure_list_completions(
        list(objects or []), _docx_list_completion_specs(interview)
    )
    objects = configured_objects

    output_defs_path = _resolve_template_path("output_defs.mako")
    question_library_path = _resolve_template_path("question_library.mako")
    output_mako_ref = get_output_mako_package_and_path(output_mako_choice)
    output_mako_path = _resolve_template_path(output_mako_ref)
    with open(output_defs_path, "r", encoding="utf-8") as defs_handle:
        output_defs_text = defs_handle.read()
    with open(question_library_path, "r", encoding="utf-8") as library_handle:
        question_library_text = library_handle.read()
    with open(output_mako_path, "r", encoding="utf-8") as mako_handle:
        output_mako_text = mako_handle.read()

    # The question library ships as its own file so authors can keep it in sync
    # with AssemblyLine's ql_baseline.yml, but its defs have to be part of the same
    # Mako template as the output template that calls them.
    template_text = (
        output_defs_text + "\n" + question_library_text + "\n" + output_mako_text
    )
    # This template renders docassemble YAML, not HTML output.
    template = mako.template.Template(
        template_text, input_encoding="utf-8"
    )  # nosec B702

    questions = getattr(interview, "questions", None)
    can_render_question_order = hasattr(interview, "draft_screen_order") and getattr(
        questions, "gathered", False
    )
    if screen_reordered is None:
        # The interview order block needs both the authored question screens and any
        # built-in fields (e.g., users.gather(), docket_number) so the generated
        # interview actually asks for values it references in review/download screens.
        # `draft_screen_order()` includes built-ins and signatures in a sensible order.
        if can_render_question_order:
            screen_reordered = list(interview.draft_screen_order())
        else:
            screen_reordered = []
    screen_reordered = _without_list_item_fields(screen_reordered, list_completions)
    rendered_questions = _without_list_item_fields(
        interview.questions, list_completions
    )
    for question in screen_reordered:
        if isinstance(question, DAQuestion) and not hasattr(question, "type"):
            question.type = "question"
    for field in [
        *interview.all_fields,
        *(
            field
            for screen in screen_reordered
            for field in getattr(screen, "field_list", [])
        ),
    ]:
        if isinstance(field, DAField):
            field.ensure_choices()

    screen_triggers: List[str] = []
    for screen in screen_reordered:
        if (
            isinstance(screen, DAQuestion)
            and screen.type == "question"
            and (
                screen.needs_continue_button_field
                or (hasattr(screen, "field_list") and screen.field_list)
            )
        ):
            if screen.needs_continue_button_field:
                screen_triggers.append(varname(screen.question_text))
            else:
                screen_triggers.append(
                    screen.field_list[0].trigger_gather(
                        custom_plurals=interview.all_fields.custom_people_plurals.values()
                    )
                )
        else:
            screen_triggers.append(
                screen.trigger_gather(
                    custom_plurals=interview.all_fields.custom_people_plurals.values()
                )
            )
    navigation_sections, section_assignments = _navigation_sections_and_assignments(
        interview, screen_reordered, screen_triggers
    )
    if can_render_question_order and questions is not None:
        interview_order_lines = questions.interview_order_list(
            interview.all_fields,
            screen_reordered,
            sections=section_assignments,
        )
    else:
        interview_order_lines = []

    review_collections = interview.all_fields.review_collections(screen_reordered)

    context = {
        "interview": interview,
        "rendered_questions": rendered_questions,
        "objects": objects or [],
        "baseline_questions": baseline_question_specs(interview, objects or []),
        "generate_download_screen": include_download_screen,
        "screen_reordered": screen_reordered,
        "review_collections": review_collections,
        "review_entries": build_review_entries(review_collections, screen_reordered),
        "table_edit_attributes": table_edit_attributes,
        "navigation_sections": navigation_sections,
        "interview_order_lines": interview_order_lines,
        "package_version_number": __version__,
        "action_button_html": action_button_html,
        "currency": currency,
        "indent": indent,
        "showifdef": showifdef,
        "today": today,
        "url_action": url_action,
        "word": word,
        "yesno": yesno,
        "single_paragraph": single_paragraph,
        "escape_double_quoted_yaml": escape_double_quoted_yaml,
        "oneline": oneline,
        "indent_by": indent_by,
        "base_name": base_name,
        "document_names": document_names,
        "using_string": using_string,
        "fix_id": fix_id,
        "varname": varname,
        "remove_multiple_appearance_indicator": remove_multiple_appearance_indicator,
        "attachment_reference": attachment_reference,
        "row_attachment_expression": row_attachment_expression,
        "row_family_yaml": row_family_yaml,
        "docx_list_completion_yaml": docx_list_completion_yaml,
        "list_completions": list_completions,
        "list_item_variable": list_item_variable,
        "list_item_label": list_item_label,
        "singular_label": singular_label,
        "FIELD_TYPE_YAML": generator_constants.FIELD_TYPE_YAML,
        "signature_fields_expression": signature_fields_expression,
        "item_lists": lists_that_may_run_short(objects or []),
    }
    yaml_text = _tidy_generated_yaml(template.render(**context))
    return _tidy_generated_yaml(_repair_generated_yaml_with_lint(yaml_text, interview))


_NEXT_STEPS_RUNTIME_REPLACEMENTS = {
    "interview.intro_prompt": "al_next_steps_intro_prompt",
    "interview.title": "al_next_steps_title",
    "interview.next_steps_document_title": "al_next_steps_document_title",
    "interview.next_steps_document_purpose": "al_next_steps_document_purpose",
    "interview.next_steps_document_concept": "al_next_steps_document_purpose",
    "interview.customize_next_steps": "al_next_steps_enabled",
    'interview.custom_next_steps_instructions["what_happens_next"]': "al_next_steps_what_happens_next",
    'interview.custom_next_steps_instructions["what_can_decision_maker_do"]': "al_next_steps_what_can_decision_maker_do",
    'interview.custom_next_steps_instructions["what_happens_if_i_win"]': "al_next_steps_what_happens_if_i_win",
    "interview.next_steps_help_url": "al_next_steps_help_url",
    "interview.generate_next_steps_qr_code": "al_next_steps_generate_qr_code",
}


def _runtime_next_steps_template(source_path: str) -> str:
    """Return a DOCX shell that reads stable runtime settings variables.

    The historical templates refer to the Weaver author's temporary
    ``interview`` object. That object does not exist in a generated package.
    Rewrite XML expressions in a temporary copy while leaving the bundled
    source template (used by the question-driven Weaver) untouched.
    """
    from docx import Document

    rewritten = _rewritten_docx(source_path, _rewrite_next_steps_xml)
    document = Document(io.BytesIO(rewritten) if rewritten is not None else source_path)
    return _save_next_steps_document(document)


_NEXT_STEPS_DEFAULTS: Dict[str, Any] = {
    "intro_prompt": "Your next steps",
    "title": "",
    "next_steps_document_title": "your papers",
    "next_steps_document_concept": "request",
    "customize_next_steps": True,
    "custom_next_steps_instructions": {
        "what_happens_next": "",
        "what_can_decision_maker_do": "",
        "what_happens_if_i_win": "",
    },
    "next_steps_help_url": "",
    "next_steps_help_organization": "",
    "generate_next_steps_qr_code": False,
}


def _bake_next_steps_template(
    source_path: str, customization: Optional[Mapping[str, Any]] = None
) -> str:
    """Resolve author customization now, producing an ordinary editable DOCX.

    The bundled templates are also used by the legacy wizard. Render a copy so
    their author-time expressions never become dependencies of the interview.
    """
    from docxtpl import DocxTemplate, InlineImage
    from docx.shared import Inches
    from jinja2 import Environment, StrictUndefined

    values = _NEXT_STEPS_DEFAULTS.copy()
    values.update(
        {
            key: value
            for key, value in (customization or {}).items()
            if value is not None
        }
    )
    values["intro_prompt"] = (
        values["intro_prompt"] or _NEXT_STEPS_DEFAULTS["intro_prompt"]
    )
    values.setdefault(
        "next_steps_document_purpose", values["next_steps_document_concept"]
    )
    sections = _NEXT_STEPS_DEFAULTS["custom_next_steps_instructions"]
    values["custom_next_steps_instructions"] = {
        **sections,
        **values["custom_next_steps_instructions"],
    }
    rewritten = _rewritten_docx(source_path, _rewrite_baked_next_steps_xml)
    document = DocxTemplate(io.BytesIO(rewritten) if rewritten else source_path)

    def literal_text(value: Any) -> Any:
        # Context strings are inserted without a second Jinja evaluation. Quote
        # delimiter openers now so the live DOCX render prints them literally.
        return (
            re.sub(r"\{(?=[{%#])", "{{ '{' }}", value)
            if isinstance(value, str)
            else value
        )

    text_values = {key: literal_text(value) for key, value in values.items()}
    text_values["custom_next_steps_instructions"] = {
        key: literal_text(value)
        for key, value in values["custom_next_steps_instructions"].items()
    }
    context: Dict[str, Any] = {
        "next_steps_qr_image": "",
        "interview": text_values,
        "showifdef": lambda name, default="": text_values.get(
            name.removeprefix("interview."), default
        ),
        "fix_punctuation": lambda text: (
            text
            if not text or text.rstrip().endswith((".", "!", "?", ":"))
            else text.rstrip() + "."
        ),
    }
    embed_qr = values["generate_next_steps_qr_code"] and values["next_steps_help_url"]
    if embed_qr:
        import qrcode

        # This URL is author-time data. Embed the image directly: passing QR
        # markup through Docassemble's Markdown-to-DOCX converter can encode
        # an HTML entity (e.g. &amp;) instead of the original query separator.
        qr_image = io.BytesIO()
        qrcode.make(str(values["next_steps_help_url"])).save(qr_image)
        qr_image.seek(0)
        context["next_steps_qr_image"] = InlineImage(
            document, qr_image, width=Inches(0.75)
        )
    document.render(
        context, jinja_env=Environment(undefined=StrictUndefined, autoescape=True)
    )
    if embed_qr and document.inline_shapes:
        # The QR code is the final image in each bundled template.
        document.inline_shapes[-1]._inline.docPr.set(
            "descr",
            f'QR code for more information: {text_values["next_steps_help_url"]}',
        )
    return _save_next_steps_document(document)


def _save_next_steps_document(document: Any) -> str:
    """Keep standard sections together and let long custom lists flow."""
    previous = None
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if text.startswith("{%p"):
            # The legacy shell still contains runtime control paragraphs.
            continue
        style = getattr(paragraph.style, "name", None)
        formatting = paragraph.paragraph_format
        if style == "List Paragraph":
            # A loop may emit zero or hundreds of bullets. Break the chain
            # on both sides and allow even a single long item to flow.
            formatting.keep_with_next = False
            formatting.keep_together = False
            formatting.widow_control = True
        if style != "Normal" or not (text or paragraph._p.xpath(".//w:drawing")):
            previous = None
            continue
        formatting.keep_together = True
        formatting.keep_with_next = False
        if previous is not None:
            previous.keep_with_next = True
        previous = formatting

    output = io.BytesIO()
    document.save(output)
    return _temporary_docx(output.getvalue())


def _rewritten_docx(
    source_path: str, rewrite_xml: Callable[[str], str], prefix: str = ""
) -> Optional[bytes]:
    """A DOCX with `rewrite_xml` applied to its XML parts, or None if unchanged.

    Args:
        source_path (str): the DOCX.
        rewrite_xml (Callable[[str], str]): rewrites one XML part.
        prefix (str): only rewrite parts whose name starts with this.

    Returns:
        Optional[bytes]: the rewritten DOCX, or None if nothing changed.
    """
    try:
        with zipfile.ZipFile(source_path, "r") as source_zip:
            parts = [
                (info, source_zip.read(info.filename)) for info in source_zip.infolist()
            ]
    except (OSError, zipfile.BadZipFile):
        return None
    changed = False
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as target_zip:
        for info, content in parts:
            if info.filename.startswith(prefix) and info.filename.endswith(".xml"):
                xml_text = content.decode("utf-8")
                updated = rewrite_xml(xml_text)
                if updated != xml_text:
                    changed = True
                    content = updated.encode("utf-8")
            target_zip.writestr(info, content)
    return output.getvalue() if changed else None


def _temporary_docx(content: bytes) -> str:
    """Write a DOCX to a temporary file and return its path."""
    with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as handle:
        handle.write(content)
    return handle.name


_WORD_PARAGRAPH_RE = re.compile(r"<w:p(?:\s[^>]*)?>.*?</w:p>", re.DOTALL)
_WORD_TEXT_RE = re.compile(r"(<w:t(?:\s[^>]*)?>)(.*?)(</w:t>)", re.DOTALL)


def _rewrite_next_steps_xml(xml_text: str) -> str:
    """Replace template expressions even when Word splits them across runs."""
    paragraphs, logical_values = _paragraph_texts(xml_text)

    transformed: List[str] = []
    for logical in logical_values:
        updated = logical
        for old, new in _NEXT_STEPS_RUNTIME_REPLACEMENTS.items():
            updated = updated.replace(old, new)
        updated = updated.replace(
            "[ Your local legal aid]",
            '{{ al_next_steps_help_organization or "Your local legal aid" }}',
        )
        transformed.append(updated)

    mistaken_condition = "if al_next_steps_what_can_decision_maker_do %}"
    condition_indices = [
        index
        for index, logical in enumerate(transformed)
        if mistaken_condition in logical
    ]
    if condition_indices:
        index = condition_indices[-1]
        transformed[index] = transformed[index].replace(
            mistaken_condition,
            "if al_next_steps_what_happens_if_i_win %}",
        )

    return _replace_paragraph_texts(xml_text, paragraphs, logical_values, transformed)


def _rewrite_baked_next_steps_xml(xml_text: str) -> str:
    """Replace template expressions even when Word splits them across runs."""
    paragraphs, logical_values = _paragraph_texts(xml_text)

    transformed = []
    for logical in logical_values:
        if "{{p qr_code(" in logical:
            logical = "{{ next_steps_qr_image }}"
        logical = logical.replace(
            "[ Your local legal aid]",
            '{{ interview.next_steps_help_organization or "Your local legal aid" }}',
        )
        transformed.append(logical)

    return _replace_paragraph_texts(xml_text, paragraphs, logical_values, transformed)


def _paragraph_texts(xml_text: str) -> Tuple[List[Any], List[str]]:
    """Each Word paragraph and the text it shows, with its runs joined up."""
    paragraphs = list(_WORD_PARAGRAPH_RE.finditer(xml_text))
    return paragraphs, [
        "".join(
            html.unescape(match.group(2))
            for match in _WORD_TEXT_RE.finditer(paragraph.group(0))
        )
        for paragraph in paragraphs
    ]


def _replace_paragraph_texts(
    xml_text: str,
    paragraphs: Sequence[Any],
    logical_values: Sequence[str],
    transformed: Sequence[str],
) -> str:
    """Write each changed paragraph's new text back over its runs."""
    pieces: List[str] = []
    cursor = 0
    for paragraph, original, updated in zip(paragraphs, logical_values, transformed):
        pieces.append(xml_text[cursor : paragraph.start()])
        paragraph_xml = paragraph.group(0)
        if updated == original:
            pieces.append(paragraph_xml)
        else:
            text_nodes = list(_WORD_TEXT_RE.finditer(paragraph_xml))
            node_pieces: List[str] = []
            node_cursor = 0
            remaining = updated
            for node_index, node in enumerate(text_nodes):
                node_pieces.append(paragraph_xml[node_cursor : node.start()])
                if node_index == len(text_nodes) - 1:
                    replacement = remaining
                else:
                    original_length = len(html.unescape(node.group(2)))
                    replacement = remaining[:original_length]
                    remaining = remaining[original_length:]
                escaped = html.escape(replacement, quote=False)
                node_pieces.append(node.group(1) + escaped + node.group(3))
                node_cursor = node.end()
            node_pieces.append(paragraph_xml[node_cursor:])
            pieces.append("".join(node_pieces))
        cursor = paragraph.end()
    pieces.append(xml_text[cursor:])
    return "".join(pieces)


# `users[0].pronouns`, but not `users[0].pronouns['he/him/his']` or
# `users[0].pronouns.true_values()`
_PRINTED_PRONOUNS = re.compile(rf"(?<![\w.])({_JINJA_CHAIN})\.pronouns\b(?!\s*[\[.(])")


def _list_printed_pronouns(text: str) -> str:
    """`{{ users[0].pronouns }}` -> `{{ users[0].list_pronouns() }}`."""
    return JINJA_ANY_TAG.sub(
        lambda tag: _PRINTED_PRONOUNS.sub(r"\1.list_pronouns()", tag.group(0)), text
    )


def _list_printed_pronouns_in_xml(xml_text: str) -> str:
    """:func:`_list_printed_pronouns` over each paragraph of a Word XML part."""
    if "pronouns" not in xml_text:
        return xml_text
    paragraphs, texts = _paragraph_texts(xml_text)
    updated = [_list_printed_pronouns(text) for text in texts]
    if updated == texts:
        return xml_text
    return _replace_paragraph_texts(xml_text, paragraphs, texts, updated)


def docx_with_listed_pronouns(source_path: str) -> Optional[bytes]:
    """A DOCX that prints pronouns with `list_pronouns()`, or None.

    AssemblyLine asks pronouns as checkboxes, and printing the checkbox answer
    lists every choice, ticked or not.

    Args:
        source_path (str): the DOCX template.

    Returns:
        Optional[bytes]: the rewritten DOCX, or None if nothing changed.
    """
    if not str(source_path).lower().endswith(".docx"):
        return None
    return _rewritten_docx(source_path, _list_printed_pronouns_in_xml, prefix="word/")


def _next_steps_template_path(form_type: str) -> str:
    template_map = {
        "starts_case": "next_steps_starts_case.docx",
        "existing_case": "next_steps_existing_case.docx",
        "appeal": "next_steps_appeal.docx",
        "letter": "next_steps_letter.docx",
        "other_form": "next_steps_other_form.docx",
        "other": "next_steps_other.docx",
    }
    template_name = template_map.get(form_type, "next_steps_other.docx")
    return _resolve_template_path(template_name)


def runtime_next_steps_template_for_form_type(form_type: str) -> str:
    """Reset a legacy document without disconnecting its YAML variables."""
    return _runtime_next_steps_template(_next_steps_template_path(form_type))


def bake_next_steps_template_for_form_type(
    form_type: str, customization: Optional[Mapping[str, Any]] = None
) -> str:
    """Build a customized, directly editable next-steps document."""
    return _bake_next_steps_template(
        _next_steps_template_path(form_type), customization
    )


def _assign_next_steps_template(interview: DAInterview) -> None:
    instructions_filename = f"{interview.interview_label}_next_steps.docx"
    interview.instructions = _LocalFile(
        path=bake_next_steps_template_for_form_type(
            interview.form_type,
            {
                key: getattr(interview, key, default)
                for key, default in {
                    **_NEXT_STEPS_DEFAULTS,
                    "next_steps_help_url": getattr(interview, "help_page_url", ""),
                }.items()
            },
        ),
        filename=instructions_filename,
    )


class _LocalFile:
    def __init__(self, path: str, filename: Optional[str] = None):
        self._path = path
        self.filename = filename or os.path.basename(path)

    def path(self):
        return self._path


class _LocalDAFileAdapter:
    def __init__(self, path: str):
        self._path = path
        self.filename = os.path.basename(path)

    def initialize(self, filename: Optional[str] = None, **kwargs):
        if filename:
            self.filename = filename
            self._path = os.path.join(os.path.dirname(self._path), filename)
        os.makedirs(os.path.dirname(self._path), exist_ok=True)

    def path(self):
        return self._path

    def commit(self):
        return None


def _normalize_objects(
    objects: List[Any], interview: Optional[Any] = None
) -> List[_PersonObjectSpec]:
    """Convert a list of objects (DAObject or _PersonObjectSpec) to _PersonObjectSpec.

    For objects with empty params, uses field index heuristics from the interview
    when available, then falls back to per-person defaults matching ql_baseline.yml.
    """
    quantities: Dict[str, str] = {}
    if interview is not None and hasattr(interview, "all_fields"):
        quantities = interview.all_fields._guess_people_quantities()

    result = []
    for obj in objects:
        name = str(getattr(obj, "name", "") or "")
        obj_type = str(getattr(obj, "type", "ALPeopleList") or "ALPeopleList")
        params = dict(getattr(obj, "params", None) or {})
        if not params:
            quantity = quantities.get(name)
            if quantity == "one":
                params = {"ask_number": True, "target_number": 1}
            elif quantity == "more":
                params = {"there_are_any": True}
            else:
                params = dict(_PERSON_DEFAULT_PARAMS.get(name, {}))
        result.append(_PersonObjectSpec(name=name, type=obj_type, params=params))
    return result


def generate_interview_artifacts(
    interview: DAInterview,
    *,
    include_download_screen: bool = True,
    create_package_archive: bool = True,
    output_mako_choice: Optional[str] = None,
    yaml_output_file: Optional[Any] = None,
    package_output_file: Optional[Any] = None,
    objects: Optional[List[Any]] = None,
) -> WeaverInterviewArtifacts:
    yaml_filename = f"{interview.interview_label}.yml"
    chosen_output_mako_raw = output_mako_choice
    if chosen_output_mako_raw is None:
        chosen_output_mako_raw = getattr(
            interview,
            "output_mako_choice",
            "Default configuration:standard AssemblyLine",
        )
    chosen_output_mako = (
        chosen_output_mako_raw
        if isinstance(chosen_output_mako_raw, str)
        else "Default configuration:standard AssemblyLine"
    )
    if objects is None:
        resolved_objects: List[_PersonObjectSpec] = (
            interview._guess_objects_list()
            if hasattr(interview, "_guess_objects_list")
            else []
        )
    else:
        resolved_objects = _normalize_objects(objects, interview=interview)
    yaml_text = _render_interview_yaml(
        interview=interview,
        include_download_screen=include_download_screen,
        output_mako_choice=chosen_output_mako,
        objects=resolved_objects,
        screen_reordered=None,
    )
    pronoun_template_copies: Dict[str, str] = {}
    for template in interview.uploaded_templates:
        pronoun_copy = docx_with_listed_pronouns(template.path())
        if pronoun_copy:
            pronoun_template_copies[template.filename] = _temporary_docx(pronoun_copy)
    templates = [
        (
            _LocalFile(pronoun_template_copies[template.filename], template.filename)
            if template.filename in pronoun_template_copies
            else template
        )
        for template in interview.uploaded_templates
    ]

    yaml_file = yaml_output_file or DAFile(filename=yaml_filename)
    yaml_file.initialize(filename=yaml_filename)
    with open(yaml_file.path(), "w", encoding="utf-8") as handle:
        handle.write(yaml_text)
    yaml_file.commit()

    package_file = None
    if create_package_archive:
        include_next_steps = getattr(interview, "include_next_steps", True)
        if include_next_steps and not hasattr(interview, "instructions"):
            _assign_next_steps_template(interview)

        folders_and_files = {
            "questions": [yaml_file],
            "modules": [],
            "static": [],
            "sources": [],
            "templates": [],
        }
        if include_download_screen:
            if include_next_steps and hasattr(interview, "instructions"):
                folders_and_files["templates"] = [interview.instructions] + templates
            else:
                folders_and_files["templates"] = templates

        package_info = interview.package_info()
        if interview.author and str(interview.author).splitlines():
            default_vals = {
                "author name and email": str(interview.author).splitlines()[0]
            }
            package_info["author_name"] = default_vals["author name and email"]
        else:
            default_vals = {"author name and email": "author@example.com"}

        package_file = create_package_zip(
            interview.package_title,
            package_info,
            default_vals,
            folders_and_files,
            fileobj=package_output_file,
        )

    return WeaverInterviewArtifacts(
        yaml_text=yaml_text,
        yaml_file=yaml_file,
        package_file=package_file,
        pronoun_template_copies=pronoun_template_copies,
    )


def _apply_field_name_normalization(
    input_path: str,
    *,
    output_dir: Optional[str],
    exact_name: str,
    normalize_field_names: bool,
) -> Tuple[List[Tuple[str, str]], bool, str]:
    """Work out, and optionally apply, the field renames worth making.

    Renaming happens on a copy. The caller handed us a path to their own file,
    and a draft-generation call has no business rewriting it.

    Args:
        input_path (str): the template the caller gave us.
        output_dir (Optional[str]): where generated files go, if anywhere.
        exact_name (str): the filename the template should keep.
        normalize_field_names (bool): whether to write the renames out.

    Returns:
        Tuple[List[Tuple[str, str]], bool, str]: the suggested renames, whether
        they were applied, and the path to use as the template from here on.
    """
    if not input_path.lower().endswith(".pdf"):
        return [], False, input_path
    try:
        field_names = [
            item[0]
            for item in _make_static_file_from_path(
                input_path, filename=exact_name
            ).get_pdf_fields()
        ]
    except Exception as exc:
        log(f"Unable to read fields from {input_path}: {exc!r}")
        return [], False, input_path

    renames = suggested_field_renames(field_names)
    if not renames or not normalize_field_names:
        return renames, False, input_path

    working_dir = output_dir or tempfile.mkdtemp(prefix="alweaver-normalize-")
    os.makedirs(working_dir, exist_ok=True)
    renamed_path = os.path.join(working_dir, f"normalized_{exact_name}")
    shutil.copyfile(input_path, renamed_path)
    try:
        formfyxer.rename_pdf_fields(renamed_path, renamed_path, dict(renames))
    except Exception as exc:
        log(f"Unable to rename fields in {input_path}: {exc!r}")
        return renames, False, input_path
    return renames, True, renamed_path


@dataclass
class DocumentName:
    """What one template is called once the interview assembles it.

    Attributes:
        variable (str): the `ALDocument` the template is attached to.
        filename (str): the name the finished document is downloaded under.
    """

    variable: str
    filename: str


def document_names(
    filenames: Sequence[str], taken: Optional[Iterable[str]] = None
) -> Dict[str, DocumentName]:
    """Name the document each template becomes, so no two share a name.

    A document is normally named after its template with the extension dropped:
    `petition.pdf` becomes `petition`. Two templates that differ only by
    extension -- a form and the DOCX cover letter filed with it, both called
    `petition` -- would then be one `ALDocument` that two attachments write to,
    with both downloads landing on the same filename. Those keep the extension
    instead, as `petition_pdf` and `petition_docx`, because the extension is
    what actually tells them apart. A number is the last resort, not the first.

    Args:
        filenames (Sequence[str]): the template filenames, in bundle order.
        taken (Optional[Iterable[str]]): variable names already spoken for,
            which the results must avoid.

    Returns:
        Dict[str, DocumentName]: template filename -> the names it gets.
    """
    reserved = {str(name) for name in (taken or [])}
    by_stem: Dict[str, List[str]] = defaultdict(list)
    for filename in filenames:
        by_stem[varname(base_name(filename))].append(filename)

    names: Dict[str, DocumentName] = {}
    used: Set[str] = set(reserved)
    for filename in filenames:
        stem = base_name(filename)
        label = stem
        if len(by_stem[varname(stem)]) > 1 or varname(stem) in reserved:
            extension = os.path.splitext(filename)[1].lstrip(".").lower()
            if extension:
                label = f"{stem}_{extension}"
        variable = varname(label)
        root_label, root_variable = label, variable
        counter = 1
        while variable in used:
            counter += 1
            label = f"{root_label}_{counter}"
            variable = f"{root_variable}_{counter}"
        used.add(variable)
        names[filename] = DocumentName(variable=variable, filename=label)
    return names


def _resolve_template_inputs(
    primary: TemplateInput,
    additional: Optional[Sequence[Union[str, TemplateInput]]],
) -> List[TemplateInput]:
    """Put the templates in order, give each one a usable, distinct filename.

    Names are made safe first: a template Docassemble cannot resolve by the
    name written in the YAML -- anything with a space, a parenthesis or an
    accent in it -- would leave the finished interview reporting a missing
    template for a file sitting right there in the project.

    Two uploads can arrive with the same name, and two files cannot share one
    name in a package, so repeats are suffixed. Templates whose names differ
    only by extension keep both names: `document_names` tells those apart.

    Args:
        primary (TemplateInput): the lead document, which names the interview.
        additional (Optional[Sequence[Union[str, TemplateInput]]]): further
            templates, as paths or as :class:`TemplateInput`.

    Returns:
        List[TemplateInput]: every template, in order, with `exact_name` set.

    Raises:
        FileNotFoundError: if any of the additional templates is missing.
    """
    candidates: List[TemplateInput] = [primary]
    for entry in additional or []:
        candidate = (
            TemplateInput(path=entry) if isinstance(entry, str) else copy.copy(entry)
        )
        if not os.path.exists(candidate.path):
            raise FileNotFoundError(f"Template file not found: {candidate.path}")
        candidates.append(candidate)

    names = unique_project_filenames(
        [
            str(candidate.exact_name or os.path.basename(candidate.path))
            for candidate in candidates
        ]
    )
    return [
        TemplateInput(path=candidate.path, exact_name=name)
        for candidate, name in zip(candidates, names)
    ]


def generate_interview_from_path(
    input_path: str,
    *,
    output_dir: Optional[str] = None,
    title: Optional[str] = None,
    exact_name: Optional[str] = None,
    jurisdiction: Optional[str] = None,
    categories: Optional[str] = None,
    default_country_code: str = "US",
    output_mako_choice: str = "Default configuration:standard AssemblyLine",
    create_package_zip: bool = True,
    include_next_steps: bool = True,
    include_download_screen: bool = True,
    copy_baseline_questions: bool = True,
    separate_main_order: bool = False,
    use_llm_assist: bool = False,
    help_page_url: Optional[str] = None,
    help_page_title: Optional[str] = None,
    help_source_text: Optional[str] = None,
    interview_overrides: Optional[Dict[str, Any]] = None,
    field_definitions: Optional[List[FieldDefinition]] = None,
    screen_definitions: Optional[List[Screen]] = None,
    normalize_field_names: bool = False,
    additional_templates: Optional[Sequence[Union[str, TemplateInput]]] = None,
) -> WeaverGenerationResult:
    """Weave one or more templates into a single draft interview.

    ``input_path`` is the lead document: the interview takes its title and
    filename from that one, and every template contributes fields, an
    ``attachment`` block and an entry in the ``ALDocumentBundle``.
    """
    if not os.path.exists(input_path):
        raise FileNotFoundError(f"Template file not found: {input_path}")
    if isinstance(interview_overrides, str):
        try:
            interview_overrides = json.loads(interview_overrides)
        except (json.JSONDecodeError, TypeError):
            raise ValueError("interview_overrides must be a dict, not a string")
    if interview_overrides is not None and not isinstance(interview_overrides, dict):
        raise TypeError(
            f"interview_overrides must be a dict, got {type(interview_overrides).__name__}"
        )
    _ensure_current_question_package()
    resolved_exact_name = os.path.basename(
        str(exact_name or os.path.basename(input_path) or input_path).strip()
    )
    template_inputs = _resolve_template_inputs(
        TemplateInput(path=input_path, exact_name=resolved_exact_name),
        additional_templates,
    )
    resolved_exact_name = str(template_inputs[0].exact_name)

    suggested_renames: List[Tuple[str, str]] = []
    suggested_renames_by_template: Dict[str, List[Tuple[str, str]]] = {}
    normalized_template_paths: Dict[str, str] = {}
    template_notes: List[str] = []
    renames_applied = False
    da_files: List[Union[DAFile, DAStaticFile]] = []
    for template_input in template_inputs:
        template_name = str(template_input.exact_name)
        from .field_labeling import assess_template

        try:
            assessment = assess_template(template_input.path)
            template_notes.extend(
                f"{template_name}: {issue['field']}: {issue['message']}"
                for issue in assessment["issues"]
                if issue["code"] == "signature_type"
            )
        except Exception as exc:
            log(f"Unable to assess template field labels: {exc!r}")
        (
            template_renames,
            template_renames_applied,
            template_path,
        ) = _apply_field_name_normalization(
            template_input.path,
            output_dir=output_dir,
            exact_name=template_name,
            normalize_field_names=normalize_field_names,
        )
        if template_renames:
            suggested_renames_by_template[template_name] = template_renames
            for rename in template_renames:
                if rename not in suggested_renames:
                    suggested_renames.append(rename)
        if template_renames_applied:
            renames_applied = True
            normalized_template_paths[template_name] = template_path
        da_files.append(
            _make_static_file_from_path(template_path, filename=template_name)
        )
    input_path = template_inputs[0].path
    da_file: Union[DAFile, DAStaticFile, List[Union[DAFile, DAStaticFile]]] = (
        da_files[0] if len(da_files) == 1 else list(da_files)
    )

    merged_screens = None
    if screen_definitions:
        merged_screens = _merge_field_definitions_into_screens(
            screen_definitions, field_definitions
        )

    dependency_jurisdiction = jurisdiction
    if dependency_jurisdiction is None and interview_overrides:
        dependency_jurisdiction = interview_overrides.get("state")
        if dependency_jurisdiction is None:
            dependency_jurisdiction = interview_overrides.get("jurisdiction")
    if isinstance(dependency_jurisdiction, str) and "+" in dependency_jurisdiction:
        dependency_jurisdiction = dependency_jurisdiction.rsplit("+", 1)[-1]

    interview = DAInterview()
    # The default getting-started copy and optional LLM metadata are generated
    # during auto assignment, so expose the output mode before that work starts.
    interview.include_download_screen = bool(include_download_screen)
    interview.auto_assign_attributes(
        input_file=da_file,
        title=title,
        jurisdiction=dependency_jurisdiction,
        categories=categories,
        default_country_code=default_country_code,
        screens=merged_screens,
    )

    interview.output_mako_choice = output_mako_choice
    interview.include_next_steps = include_next_steps
    interview.copy_baseline_questions = bool(copy_baseline_questions)
    interview.separate_main_order = bool(separate_main_order)
    interview.use_llm_assist = bool(use_llm_assist)
    if help_page_url is not None:
        interview.help_page_url = str(help_page_url).strip()
    if help_page_title is not None:
        interview.help_page_title = str(help_page_title).strip()
    if help_source_text is not None:
        interview.help_source_text = str(help_source_text)

    override_title_requested = False
    if interview_overrides:
        override_title_requested = bool(
            str(interview_overrides.get("title", "") or "").strip()
        )
        for key, value in interview_overrides.items():
            setattr(interview, key, value)

    if not hasattr(interview, "categories"):
        interview.categories = DADict(elements={}, auto_gather=False, gathered=True)
    if not hasattr(interview, "has_other_categories"):
        interview.has_other_categories = False
    if not hasattr(interview, "other_categories"):
        interview.other_categories = ""
    if not hasattr(interview, "original_form"):
        interview.original_form = ""
    if not hasattr(interview, "help_page_url"):
        interview.help_page_url = ""
    if not hasattr(interview, "help_page_title"):
        interview.help_page_title = ""
    if not hasattr(interview, "help_source_text"):
        interview.help_source_text = ""
    if not hasattr(interview, "use_llm_assist"):
        interview.use_llm_assist = bool(use_llm_assist)
    if not hasattr(interview, "state"):
        interview.state = ""
    if not hasattr(interview, "landing_page_url"):
        interview.landing_page_url = ""
    if not hasattr(interview, "efiling_enabled"):
        interview.efiling_enabled = False
    if not hasattr(interview, "integrated_efiling"):
        interview.integrated_efiling = False
    if not hasattr(interview, "integrated_email_filing"):
        interview.integrated_email_filing = False
    if not hasattr(interview, "requires_notarization"):
        interview.requires_notarization = False
    if not hasattr(interview, "unlisted"):
        interview.unlisted = False
    if not hasattr(interview, "footer"):
        interview.footer = ""
    if not hasattr(interview, "when_you_are_finished"):
        interview.when_you_are_finished = ""
    if hasattr(interview, "help_page_url") and str(interview.help_page_url).strip():
        interview.help_page_url = str(interview.help_page_url).strip()
        if not is_url(interview.help_page_url):
            raise ValueError("help_page_url must be a valid URL.")
    else:
        interview.help_page_url = ""
    if hasattr(interview, "help_page_title"):
        interview.help_page_title = str(interview.help_page_title or "").strip()
    if hasattr(interview, "help_source_text"):
        interview.help_source_text = str(interview.help_source_text or "")

    added_fields = _apply_field_definitions_to_interview(interview, field_definitions)
    if getattr(interview, "object_types", {}):
        interview.apply_object_types()
    if screen_definitions:
        for screen in merged_screens or []:
            for field_entry in screen.get("fields", []) or []:
                field_name = field_entry.get("field")
                if field_name:
                    _ensure_field_in_interview(interview, field_name)
                    if field_name == "trial_court_circuit":
                        for existing in interview.all_fields:
                            if existing.variable == field_name:
                                existing.group = DAFieldGroup.CUSTOM
    elif added_fields or field_definitions or getattr(interview, "object_types", {}):
        interview.questions.clear()
        interview.auto_group_fields()

    llm_enabled = bool(getattr(interview, "use_llm_assist", False))
    if llm_enabled:
        log(
            "ALWeaver generate_interview_from_path: AI assist enabled "
            f"exact_name={resolved_exact_name!r} "
            f"help_page_url={getattr(interview, 'help_page_url', '')!r} "
            f"help_source_chars={len(str(getattr(interview, 'help_source_text', '') or ''))}",
            "info",
        )
        interview._prefetch_reference_site()
        with interview._plain_wording_in_one_call():
            structure_request = interview.ask_for_structure()
            interview.llm_prefill_metadata(apply=True)
            interview.llm_predict_state(apply=True)
            interview.llm_propose_structure(
                apply=True,
                regroup=not bool(screen_definitions),
                request=structure_request,
            )
            interview.llm_refine_field_labels(apply=True)
            if not screen_definitions:
                interview.llm_group_fields(apply=True)

    interview.choose_title(
        typed_title=str(title or ""),
        filename="" if override_title_requested else str(exact_name or ""),
    )
    # Names the caller set outright stay as they set them
    for key in ("title", "short_title", "short_filename_with_spaces", "short_filename"):
        if interview_overrides and key in interview_overrides:
            setattr(interview, key, interview_overrides[key])

    interview_label = varname(interview.title)
    if not interview_label:
        interview_label = varname("ending_variable_" + interview.title)
    interview.interview_label = interview_label.lower()
    log(
        "ALWeaver generate_interview_from_path: final naming "
        f"title={interview.title!r} interview_label={interview.interview_label!r} "
        f"package_title={interview.package_title!r}",
        "info",
    )

    if include_next_steps:
        _assign_next_steps_template(interview)

    if output_dir:
        os.makedirs(output_dir, exist_ok=True)
        yaml_path = os.path.join(output_dir, f"{interview.interview_label}.yml")
    else:
        tmp_dir = tempfile.mkdtemp()
        yaml_path = os.path.join(tmp_dir, f"{interview.interview_label}.yml")
    yaml_output_file = _LocalDAFileAdapter(yaml_path)

    package_output_file = None
    if create_package_zip:
        if output_dir:
            package_zip_path = os.path.join(
                output_dir, f"docassemble-{interview.package_title}.zip"
            )
        else:
            package_zip_path = os.path.join(
                os.path.dirname(yaml_path),
                f"docassemble-{interview.package_title}.zip",
            )
        package_output_file = _LocalDAFileAdapter(package_zip_path)
    else:
        package_zip_path = None

    artifacts = generate_interview_artifacts(
        interview=interview,
        include_download_screen=include_download_screen,
        create_package_archive=create_package_zip,
        output_mako_choice=output_mako_choice,
        yaml_output_file=yaml_output_file,
        package_output_file=package_output_file,
    )

    yaml_path = artifacts.yaml_file.path()
    for template_name, copy_path in artifacts.pronoun_template_copies.items():
        normalized_template_paths[template_name] = copy_path
        template_notes.append(
            f"{template_name} printed pronouns as the raw checkbox answer, "
            "which lists every choice. The packaged copy uses "
            "list_pronouns() so it shows only the ones chosen."
        )
    if artifacts.package_file:
        package_zip_path = artifacts.package_file.path()

    generated_template_paths: List[str] = []
    if include_next_steps and hasattr(interview, "instructions"):
        next_steps_output_path = os.path.join(
            os.path.dirname(yaml_path), interview.instructions.filename
        )
        shutil.copyfile(interview.instructions.path(), next_steps_output_path)
        generated_template_paths.append(next_steps_output_path)

    generation_warnings = interview.all_fields.cross_template_type_warnings()
    generation_warnings.extend(interview.all_fields.notes_for_author())
    generation_warnings.extend(template_notes)
    if interview.has_all_unlabeled_pdfs():
        generation_warnings.append(
            "No fillable PDF fields were detected. Weaver created a general "
            "interview scaffold without PDF field mappings; review it and add "
            "the questions and mappings needed to complete this document."
        )

    return WeaverGenerationResult(
        yaml_text=artifacts.yaml_text,
        yaml_path=yaml_path,
        package_zip_path=package_zip_path,
        template_paths=generated_template_paths,
        suggested_renames=suggested_renames,
        renames_applied=renames_applied,
        suggested_renames_by_template=suggested_renames_by_template,
        normalized_template_paths=normalized_template_paths,
        warnings=generation_warnings,
        template_names=[
            str(template_input.exact_name) for template_input in template_inputs
        ],
    )
