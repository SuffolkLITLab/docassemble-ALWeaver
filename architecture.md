# Assembly Line Weaver Architecture

The AssemblyLine Weaver is a collection of Python modules and Docassemble YAML
interviews that provides a step-by-step graphical process for building draft
Docassemble interviews. It is optimized for quickly building a skeleton project.
The assumption is that the most common use cases will be for building court
forms or court-form like automations.

For a high-level overview of the components of the AssemblyLine project, see:
https://suffolklitlab.org/docassemble-AssemblyLine-documentation/docs/al_project_architecture

## Overview

YAML files contain interactive questions and answers. One Python module contains
a list of strings that are handled specially when recognizing fields in PDF and
Word documents. The remaining modules are used as the engine of the draft
interview automation process. This package also contains tests and templates
that are used to standardize the automation process.

## Key files

### YAML files (in docassemble/ALWeaver/data/questions)

File you should run in the browser:
- `assembly_line.yml` can be run directly on a Docassemble server and references
  the other YAML files in the same directory

Other files:
- `config.yml`: frontend to help developers continue building the configuration
  system (not for end users)
- `docx_field_tester.yml`: logic for DOCX template validation
- `feedback.yml`: Feedback form that lets users report issues on GitHub
  in-context
- `pdf_field_test.yml`: logic for PDF template validation
- `visual.yml`: controls visual elements in the Weaver - essentially a theme

### Source files in docassemble/ALWeaver/data/sources

- `configuration_capabilities.yml`: currently describes the list of optional
  packages someone can install in a generated package with the
  Weaver--envisioned to allow more flexible configuration in the future
The Mako templates that build the YAML the Weaver produces live in
`docassemble/ALWeaver/data/templates`: `output.mako` is the body,
`output_defs.mako` holds shared helpers, and `question_library.mako` holds the
AssemblyLine person questions copied into a generated interview.
`_render_interview_yaml()` (`interview_generator.py`) resolves and concatenates
them. `question_library.py` decides which of those person questions a set of
objects needs: `baseline_question_specs()` answers that while an interview is
being generated, and `library_catalog()` answers it for a file that already
exists, which is what the editor's "AssemblyLine question library" item in the
Add-a-block menu offers over `/al/editor/api/question-library`. The blocks are
rendered from the same template either way, so a question copied in a week
after the project was created is the one the Weaver would have written. The
picker also declares the people it asks about: `question-library/object` adds
an `ALPeopleList` or `ALIndividual` to the `objects:` block that already holds
people, through `add_object_declaration()`, which adds the one line rather than
re-serializing the block over the author's comments. It composes the
declaration from the quantity choice rather than accepting an expression --
an `objects:` entry is Python the interview evaluates. Declaring the list is
where it stops: what gathers the list is a decision about the interview order,
so the picker says which step to add instead of writing it.

`output.mako` branches on how many templates the interview has: one
template becomes `<label>_attachment`, and several each become an `ALDocument`
named after the file by `document_names()`, listed in the bundle in the order
they were given. That function is also what keeps two templates differing only
by extension apart -- `petition.pdf` and `petition.docx` become `petition_pdf`
and `petition_docx`, since the extension is what actually distinguishes them.
`generate_interview_from_path()` takes the lead template plus
`additional_templates`, so a filing made of a petition, an affidavit and a
cover sheet is drafted in one pass. (An older `data/sources/output_patterns.yml` no longer exists;
`assembly_line.yml` still names it in a `DAInterview.using(template_path=...)`
argument that is not read.)

`review_screen.py` decides what the generated review screen contains, and
`output_defs.mako` only renders it. Entries are grouped by the question screen
that asked for them, in asking order, so the recap reads like the interview
rather than like a list of variables; lists keep a `.revisit` entry of their own,
because "Edit" there has to reach the whole list. Every value is written so an
undefined variable renders empty -- `showifdef()`, or a `defined()` guard around
`currency()` and `yesno()`, which would otherwise report a confident wrong answer
for a question nobody was asked. The same module decides what a revisit table's
`edit:` may contain: Docassemble seeks every variable named there, so signatures
are left out rather than demanded from a table row.

This directory also contains test files for unit testing with ALKiln (see below for more information.)

The editor can create an ALKiln smoke test with a new project. The checked-by-
default creation option calls ALDashboard's YAML fixture generator and stores
the resulting `.feature` file in the Playground Sources area. Generated tests
do not carry a parallel screen inventory. Weaver reserves
`weaver_it_runs.feature` as its one sync-managed smoke test. Syncing that file
is additive: newly inferred fixture rows are proposed in a diff, but stale rows
are left alone because ALKiln safely ignores them. Other feature files are
listed in the Tests workspace but are never overwritten by sync.

New in the Tests workspace or Sources opens a choice between the static “it
runs” generator and ALDashboard's generator for a pasted Docassemble variables
JSON export. The latter always creates a new, user-named feature. A live debug
session can prefill that mode from its current simplified variable snapshot via
“Save as Kiln test,” including the current screen as the story's destination.
The Tests workspace is available from both the Interview menu and Sources.
Both generators enable ALKiln's all-pages accessibility mode by default by
placing `I check all pages for accessibility issues` immediately after the
interview-start step. The creation/sync modal can turn it off explicitly, and
additive sync changes only that configuration step plus newly inferred rows.
For the managed test, the author separately chooses the runnable YAML
entrypoint and which project YAML files static analysis reads. Analysis
defaults to all project YAML files for compatibility; the entrypoint is always
included even if the submitted checklist omits it. This matters for packages
with several runnable interviews that share only some supporting YAML.

Docassemble Playground storage has no section corresponding to an arbitrary
repository-root `.github` directory. Weaver therefore does not pretend to
round-trip that directory through the Playground. When the GitHub package
manifest lists at least one `.feature` source, the GitHub publisher adds the
standard `.github/workflows/run_interview_tests.yml` ALKiln workflow directly
to its temporary repository tree. Publishing without a feature adds no
workflow. The generated workflow is consequently reproducible from Playground
state and does not need a hidden copy there.

### Static files in docassemble/ALWeaver/data/static

These files are primarily the front-end interface files, including images and
CSS.

The graphical editor treats the Playground YAML source as authoritative. The
metadata source tab saves through `/al/editor/api/file/metadata`, which requires
the revision returned by the file-read endpoint and replaces only existing
`metadata`, `include`, and `default screen parts` document bodies. If those
documents cannot be identified safely, the scoped save is rejected and the user
must use full source mode. This is an interim safeguard pending the general
revisioned source-patch model.

Weaver's editor settings use Docassemble's own key style — lowercase words,
grouped under one heading:

```yaml
weaver:
  assistant: True            # the editing assistant; on unless set to False
  assistant model: gpt-5-mini
  runtime inspector: True    # developer interview debugger; set False to hide
  source patch api: False    # opt-in
```

A flat `weaver assistant:` key works too, and the older `WEAVER_ENABLE_*`
spellings — plus the matching environment variables — are still honoured so
existing installs keep working.

The Projects menu offers “Switch Playground” when Docassemble's `enable
playground` and `enable sharing playgrounds` settings are both enabled. It uses
Docassemble's own list of active administrators and developers, excluding
disabled accounts, and its native `playground_user` session selection. Switching
in either interface therefore applies to the other. Weaver rechecks the owner
against that list at least every 30 seconds, labels the shared workspace, and
offers “Return to my Playground.” Unsaved changes use the normal save/discard
prompt before switching. Project files, locks, previews and queued work use the
selected owner; login privileges, server administration, GitHub OAuth
credentials, debug interviews and assistant conversations stay with the
signed-in account, so two developers in one shared Playground never see or end
each other's sessions. A debug or assistant session also stays bound to the
Playground it was started in. Requests pin the displayed owner with
`X-Weaver-Playground-User` (or `playground_user_id` for browser preview/download
URLs), so a session switch in another tab returns HTTP 409 before accessing a
different owner's files. A request without that header is treated as asking for
the signed-in user's own Playground. Revoked selections return to the signed-in user's
Playground, and stale requests remain blocked until the tab reloads. A queued
job retains the Playground and, for GitHub publishing, the account credentials
chosen at submission.

The general patch beta ("source patch api") is implemented at
`POST /al/editor/api/file/patch` and is disabled by default. A request supplies the
expected SHA-256 source revision and one or more non-overlapping
`replace-range` operations. Weaver validates every range, applies the full set in
memory, runs the whole result through `validate_candidate_source()`, and performs
one Playground write only if no diagnostic is an error. The response includes the
exact resulting text, new revision, applied operations, diagnostics, and a
unified source diff; a rejected patch returns HTTP 422 with the same diagnostic
list. A stale revision returns HTTP 409 with current and optional base source for
a three-way merge; it never overwrites the newer file.

`editor_agent_validation.py` owns the single answer to "may Weaver present this
source as a valid edit?". Its pipeline is `parse_source_document()` → YAML stream
check → `parse_interview_yaml()` → Weaver source diagnostics → DAYamlChecker →
an optional deterministic ALDashboard lint that always passes `include_llm=False`.
An error-severity diagnostic blocks acceptance; warnings and infos are reported
to both the developer and the agent without blocking. The patch API, the agent's
tools and the editor's unsaved-source check all call it, so agent editing can
never acquire a weaker standard than ordinary editing.

`source_document.py` retains the original text and exact document offsets as the
authoritative representation. Parsed mappings and top-level property ranges are
analysis aids only. Empty documents, custom tags, unsupported top-level values,
comments, and formatting remain in their original source ranges, with unsupported
constructs marked as such instead of reconstructed through `yaml.dump()`.

The file-read API exposes interview text as `raw_yaml`; browser downloads
validate that field as a string before creating a file, including when the
source is intentionally empty.

Project-wide find/replace uses `POST /al/editor/api/project/search` to inspect
saved, text-editable interview, template, module, static, and source files. Its
context previews carry exact source spans and SHA-256 revisions. The matching
replace endpoint rechecks both before writing, preflights the whole selected
batch, and attempts to restore earlier files if a later write fails. Binary and
oversized files are skipped. Safe variable refactor is a separate mode: it uses
the editing assistant's deterministic variable-reference classifier, leaves
display prose unchanged, refuses ambiguous/dynamic references and name
collisions, and validates every changed interview before committing the batch.

Editor browser requests go through `editor_api_client.js`. The client enforces
same-origin credentials, structured `EditorApiError` failures, JSON response
validation, CSRF and request-ID headers, timeouts, and cancellation of
superseded reads. Write requests are deliberately not cancelled or treated as
stale by default because the server may already have applied them. The editor
announces client errors in an ARIA live alert and prevents superseded reads from
clearing newer interface state.

All `/al/editor` browser routes are same-origin and require an authenticated
Docassemble admin or developer. The editor page injects a per-session Flask-WTF
token into bootstrap state, and the centralized client sends it on every write.
No editor route is CSRF-exempt and no wildcard CORS policy is installed. Any
separate API-key integration remains outside the browser editor route family.

The editing assistant is on unless `weaver: assistant: False` turns it off. It
does not depend on the source-patch API: the agent compiles its own range
operations in process and never calls that endpoint. What it does need is a
language model, so the page bootstrap carries an `assistant_status` saying
whether one is reachable — ALToolbox leaves its client as `None` when it finds
no credentials, which is the signal used rather than a guess at config key
names. When no model is configured the panel is still offered but explains what
is missing instead of showing a composer that would fail on submit, and the
endpoints answer 503 rather than pretending the feature does not exist.

Its fundamental invariant is that the LLM proposes semantic
actions, while Weaver produces source, validates source and controls
persistence. The browser sends a working-source snapshot — the saved file with
every unsaved buffer folded in, built by `editor_validation_source.js` — and the
server binds the resulting session to one owner, project and filename. No tool
argument can change that target; unknown properties in a tool call are a schema
error precisely so a model cannot smuggle in a `project` or `filename`.

Each turn runs a bounded server-side loop: the model returns one JSON action,
`editor_agent_tools.py` compiles it into an exact source replacement against an
in-memory candidate, and the whole candidate is validated before the mutation is
kept. Rejected mutations return structured diagnostics to the model and leave the
candidate at its last valid revision, so candidate validity is monotonic. Only
low-risk tools and a small set of deliberately implemented medium-risk ones are
registered; blocks that `source_document.py` marks unsupported are readable but
never rewritten. The read-only `search_documentation` tool queries the public
Algolia DocSearch index already used by the AssemblyLine documentation site;
query length, result count and excerpts are bounded, only official documentation
URLs are returned, and the result is labelled untrusted reference data before it
is replayed to the model. Runtime tools require `WEAVER_ENABLE_RUNTIME_INSPECTOR`, wrap
the existing allowlisted `al_weaver.inspect_*` actions, and label their results
`observed_runtime` so the model cannot present a static prediction — or a seeded
scenario fixture — as observed behaviour.

Two deterministic operations are worth calling out because neither is safe as
free-text editing. `editor_agent_repair.py` fixes the two blocking diagnostics
that dominate real files — a question block with no `id`, and two blocks sharing
one — by patching exact ranges and re-validating; a repair pass is kept only if
it leaves strictly fewer blocking diagnostics. It is offered at session creation
behind an explicit `auto_heal` flag, the repairs become part of the candidate so
they appear in the diff, and Reset returns to the repaired baseline rather than
to source the validator would reject. `editor_agent_rename.py` renames variables
by classifying every appearance of a name: a reference it recognises is
rewritten, prose is left alone and reported, and anything it cannot tell apart
from a reference — a name inside a string, a call, a longer path built on the
name, an `objects:` declaration that would become an attribute path — refuses
the whole batch. `suggest_object_conversion` maps a flat family such as
`persons1_name` onto `persons[0].name.first` using the same table the Weaver
uses for PDF fields, skipping targets that are display expressions or that would
collapse two variables into one.

A turn outlives any HTTP request — the editor's own client gives up first, and
nginx closes an idle upstream read at sixty seconds by default — so it runs as
the named `weaver_editor_agent_turn_task` in Docassemble's Celery worker,
alongside project generation, and never in an in-process thread. Starting a turn
returns 202 immediately. The loop publishes each event to a short-lived,
owner-scoped progress record as it happens, and the finished turn's result lands
there too, because that is the only place the browser can still read it. That
record has its own Redis key rather than living in the session, because Stop and
the polling reads touch the session concurrently and would otherwise clobber the
turn's own writes. A record nothing has written to for two minutes is treated as
abandoned rather than believed forever.

The assistant is for small, discrete edits, so a chat is capped at ten requests
and counts down toward a prompt to apply and start a fresh one; a long
conversation makes each turn slower and vaguer and its candidate harder to
review as a single diff.

No agent step writes to the Playground. Apply re-checks that the saved file has
not moved on, re-validates the candidate, and hands the source back to the
browser as unsaved editor state that stays dirty against the revision actually on
disk; the existing Save path is what persists it. Sessions live in owner-scoped
expiring Redis records, and server logs record tool names, revisions and
validator counts but never interview text, prompts or runtime variable values.

Unsaved interview edits are tracked by `editor_dirty_state.js` per filename and
block ID, with separate source-dirty and pending-command state. Each loaded file
also has a deep-cloned saved model. Discard restores that model, while a
single-block save updates only that block's dirty state and overlays any other
unsaved local blocks on the fresh server response. Navigation decisions use the
accessible Save/Discard/Stay dialog instead of clearing a global dirty flag.

Source controls use Docassemble's own CodeMirror 6 bundle at
`/static/app/cm6.min.js` through its `window.daNewEditor()` factory. That asset
and factory are required; a missing factory raises a clear installation error
rather than silently changing the editing behavior. `daNewEditor()` attaches an
unsized `EditorView` to whatever parent it is given, so `.editor-source-container`
in `editor.css` owns the height constraint and hands overflow to `.cm-scroller`;
without that the view grows to fit the document and neither the scrollbar nor
the wheel works.

Validation uses `POST /al/editor/api/validate-source` with the source currently
visible in the editor and its base revision. Graphical block and metadata edits
are overlaid only onto their mapped source ranges to create a validation-only
snapshot; the saved Playground file is not substituted for that submitted
buffer. Diagnostics use Weaver-owned level, filename, block, source-range, and
YAML-path fields. The validation drawer identifies saved-source and
unsaved-source results explicitly.

The house-style check is separate from validation: it runs against the saved
source via `GET /al/editor/api/weaver/style-check`, is reached from the
Interview menu, and never blocks a save. Its AI suggestions are opt-in --
"Style check" sends `include_llm=0` and "Style check + AI suggestions" sends
`include_llm=1`, so a configured model on the server never decides for the
developer. The findings panel shares a `.editor-workspace` flex wrapper with
`.editor-layout`, which lets the same element dock along the bottom (short or
tall), beside the editor as a right-hand column, or over the whole window; the
choice is remembered in `localStorage` and ignored while the panel is
collapsed. Both checks draw the panel before their request goes out, so a run
started from a menu reports itself while it is happening; switching between the
two checks drops the other one's findings rather than showing them under the
new run's title.

`docassemble_compat.py` is Weaver's compatibility boundary for Docassemble
1.9.x and 1.10.x. Session orchestration uses the stable high-level functions in
`docassemble.base.functions`; raw inspection actions feature-detect the 1.10
Pluggy hook and otherwise use the populated 1.9 server implementation. The same
module owns access to initialized Flask, storage, Redis, and worker objects so
the rest of Weaver does not depend on version-specific private module paths.

The interview debugger and its runtime inspector API are enabled by default for
authenticated developers and administrators, and can be disabled with
`weaver: {runtime inspector: False}` or the legacy
`WEAVER_ENABLE_RUNTIME_INSPECTOR` setting. It creates a Docassemble session
separate from the editor and stores an owner-scoped `WeaverTargetSession`
record with an idle deadline in Redis. Browser calls use only Weaver's opaque
session ID; every lookup verifies the current developer, and public session
metadata excludes the raw Docassemble ID and any secret. Reloading looks up the
developer's most recent open session for that interview; it never creates one
automatically. End, replacement, and 30 minutes without answer-history progress
delete the underlying interview through Docassemble's normal deletion helper,
then remove its Redis record and deadline index. Polling and reloads do not
extend the deadline. A Redis record survives a failed deletion so cleanup can
retry without losing the database pointer. Owner and session locks serialize
replacement and cleanup. Only validated Weaver records targeting their owner's
Playground interview are eligible; normal saved sessions are never inferred
from filenames and deleted.

The Celery worker queues one deadline check per session, rescheduling when
Docassemble's answer-history revision has advanced. A failed check retries up
to three times, except for a rejected record or a missing Docassemble
capability, which fail the same way every time. On 1.9 the worker deletes
through the backend helpers rather than importing `docassemble.webapp.server`,
whose startup copies Playground modules (#1086). A bounded sweep during
normal editor requests provides cleanup without a configured worker. The
administrative `runtime_session_cleanup` module indexes older Weaver Redis
records and cleans overdue interviews, and the debugger's **Clean up old
sessions** action keeps just the developer's current live session.

Variable reads are simplified and omit `_internal` by default. Variable writes
never deserialize objects. Question and back operations call Docassemble through
the compatibility interface. Inspection actions are limited to four
`al_weaver.inspect_*` names, always run with `read_only=True`, and reject binary,
HTML, non-JSON, and oversized responses. Returned questions, variables, and
action data are labeled `observed_runtime` so they cannot be confused with
static-analysis findings. Weaver never chooses the next question.

The browser debugger is isolated in `editor_runtime_inspector.js`. Its main pane
runs the authoritative interview in an iframe while a sidebar follows the
current question, records visited screens and the variables changed on each
screen, and provides searchable simplified session variables. Scalars display
inline; nested values expand and use Python `True`, `False`, and `None` literals.
Boolean DADicts use their `elements` map to show a checked count and a compact,
read-only checkbox list, without duplicating options in a value dump. It can restart a
test session, reveal framework configuration and `_internal` data explicitly,
collapse the sidebar without replacing the iframe, go back, and apply a YAML test
scenario. Iframe loads trigger a fresh observation, while the iframe node itself
survives sidebar redraws so inspection cannot accidentally restart the
interview. Scenario YAML is parsed and validated on the server, never in browser
JavaScript. Scenario seeding is labeled as a fixture that may bypass earlier
questions. Question-to-source links are shown only when a stable returned
`questionName` matches a known block; otherwise the UI says that no confident
match is available.

`editor_fake_filler.js` supplies Faker-generated sample answers only to the live
debugger iframe. It decodes Docassemble field names and aliases, reads datatype
and validation metadata, and dispatches native field events so conditional
questions and address widgets update normally. Filling preserves existing
answers. The next click activates the interview's submit button, retaining its
name/value and normal validation. A frame-scoped MutationObserver resets the
control when Docassemble replaces the form through AJAX; leaving the debugger
or ending a session disconnects it. Sample values are submitted as ordinary
interview answers, so the step recorder observes them without scenario seeding.

Saving a Playground Python module is the one editor action that cannot take
effect on its own. Docassemble does not import modules from where the Playground
saves them: an interview referring to `docassemble.playground7Housing.util`
resolves that against `site-packages/docassemble/playground7Housing/`, and the
copy between the two happens only in the server's `copy_playground_modules()` at
startup — in 1.9.x from `server.py`, in 1.10.x from `webapp/develop/helpers.py`.
That is why the stock Playground redirects to `/restart` after every module save.

`editor_modules.py` implements a less disruptive version of the same contract,
and imports nothing from Docassemble so it can be tested on its own. A module
whose name Docassemble would skip — `copy_playground_modules()` only copies
`^[A-Za-z].*\.py$` — is refused at creation, save, rename, and upload rather
than saved and silently never loaded. Source that does not compile is refused
too, with the line and offset, unless the developer passes `force` to keep
unfinished work; forced saves are deliberately not installed. A module that does
not yet exist in the package directory cannot be in any worker's `sys.modules`,
so it is copied across and goes live with no restart at all. Changing, renaming,
or deleting an installed module records a per-project pending-restart flag in
Redis instead.

The restart is then deferred to the point the developer runs the interview,
starts a test session, or opens the stock Playground, where they are already
waiting on a new tab — so several module edits cost one restart rather than one
each. `weaver: restart on module save` chooses between `prompt` (the default:
ask, quoting the ten-to-thirty-second server-wide disruption, and let the
developer decline), `auto`, and `never`. `POST /al/editor/api/server/restart`
writes its polling record to Redis before calling the server's own
`restart_all()`, which takes down the worker handling the request; the status
endpoint reads the same `da:restart_status:` record shape as Docassemble's
`check_restart_status` so the two agree about what finished means. A pending
flag also clears itself whenever the server has restarted since it was set, so a
restart triggered from anywhere counts. Servers that cannot restart — restarting
disabled, or a read-only file system, where `reset.sh` refuses — get the
explanation and no button.

Starting a runtime test session bumps the interview's `da:interviewsource:`
index first. Docassemble does this itself for `/interview` requests carrying
`cache=0`, which is what "Run the interview" sends, but the session API does
not, and without it the inspector can run against a parse from before the
developer's last save.

Uploaded-file project generation runs as the named
`weaver_editor_new_project_task` in Docassemble's configured Celery worker.
Redis stores an owner-scoped job record with queued, start, finish, progress,
result, and structured-error fields, while status polling reconciles nonterminal
records against Celery. A Redis record without an associated task is marked
expired rather than reported as running. Weaver refuses the operation when the
worker module is not configured and never falls back to an in-process thread.
The editor performs this configuration preflight when the server module starts
and includes the result in its page bootstrap. Missing configuration produces a
persistent developer warning with setup documentation before an upload is
attempted, as well as a structured HTTP 503 if a client still submits one.

The `next_steps` DOCX files are templates for "next steps" documents that a user
can print and read after using an interview. They are associated with different
kinds of interviews that the Weaver can produce.

`assemblyline_settings.py` discovers supported assignments and template
contents in the current YAML file. `read_settings()` returns an `inventory`
keyed by setting name: each definition has its document's `start`/`end` source
offsets, `block_id`, `kind`, `value`, and `editable` status. These offsets belong
to the returned source revision and must be refreshed after edits. The `missing`
list contains setting names, block kinds, and standalone `source` snippets for
manual insertion. The panel exposes those snippets without creating defaults
merely because the author saves an unrelated setting.

Settings updates patch existing literal Python expressions or template content
in place. Computed, conditional, shared, duplicate, and unsupported definitions
remain available for direct source editing. A changed setting that is absent
gets its own initial code block so `defined()` and `showifdef()` consumers can
see it immediately; existing legacy managed blocks are patched in place rather
than replaced. Publishing metadata retains its separate source-preserving
update path. This contract supports future settings-panel changes without
requiring a single Weaver-owned settings block.

Generation resolves the author's next-step headings and instructions into the
DOCX itself. Authors subsequently edit those sections in Word through Templates.
The generated YAML omits fixed instructions. Embedding the QR image directly
preserves query parameters in the original URL.
The `al_next_steps_enabled` setting still controls inclusion in the bundle.
Replacing a document with the standard form-type template is an explicit action
that backs up the existing DOCX first.
Older interviews that define next-steps text variables keep their YAML controls
and use a compatible runtime template when reset.

### Python modules

- `interview_generator.py` is the primary module containing most of the Python code used by the Weaver
- `advertise_capabilities.py` is part of the plugin-able configuration system - it tells the server what optional dependencies this Weaver can add to a generated interview file
- `custom_values.py` is used to scan the server for packages that contain custom configuration settings for the Weaver
- `draggable_table.py` is used by the Weaver frontend to allow rearranging long lists of fields
- `field_grouping.py` is a copy of some features from [FormyFyxer](https://github.com/SuffolkLITLab/FormFyxer) that power the "I'm feeling lucky" button (should be deprecated)
- `generator_constants.py` contains several lists of rules for how to transform PDF field names like `users_name_full` into Docassemble objects like `users[0].name`, as well as indicating reserved DOCX variable names that are handled by questions in the AssemblyLine's question library
- `api_editor.py` is HTTP orchestration for the graphical editor; the editing business logic lives in the modules below
- `editor_utils.py` parses interview-order code into source-preserving steps. The order builder supports `for` loops (`target`, `iterable`, and nested `children`), single-target assignments (`target` and `expression`), comments, and `break`/`continue`, alongside conditions, screens, gathers, sections, and calls. Assignment values and iterable expressions use the shared expression editor. Both order-writing APIs validate Python syntax and loop control placement before saving. Unsupported suites, including `for/else`, remain intact raw steps. The interview report traverses loop bodies and charts loop exits and continuation edges.
- `editor_agent_validation.py` is the one whole-candidate validator, plus the diagnostic normalisation the editor's error drawer consumes
- `editor_agent_models.py` holds the agent session, candidate, turn and tool-result records and their owner-scoped Redis persistence
- `editor_agent_tools.py` is the semantic tool registry — the security and accuracy boundary for everything the model can do
- `documentation_search.py` is the bounded client for the public AssemblyLine Algolia DocSearch index used by the assistant's read-only documentation lookup
- `editor_agent_repair.py` deterministically fixes missing and duplicate block ids so a mechanical problem does not stop the assistant from starting
- `editor_agent_rename.py` classifies every appearance of a variable name and renames only the references it can positively recognise
- `editor_agent_context.py` assembles the compact interview context a turn is given, fencing untrusted reference material
- `editor_agent.py` runs the bounded agent loop and the explicit final validation pass
- `document_bundles.py` reads and edits the documents an interview assembles, and reports which template files nothing in the interview uses yet: which `ALDocument` fills which template, what order each `ALDocumentBundle` lists them in, and the `enabled` rule that decides whether one is in the download. Both edits rewrite a single keyword argument inside one `objects:` declaration, leaving the rest of the block's text and comments alone
- `template_analysis.py` is the engine behind the editor's **Import into this interview** action: it runs the generator over one template and keeps only what an existing interview is missing -- the `attachment` block, screens for fields nothing asks about yet, and the `objects` those screens need. On a template already imported it offers a freshly read attachment block instead, which is how a form the court has revised gets its new fields. Reading a template stays available for the life of a project, not only while it is being created
- Template setup also removes individual bundle entries or deletes a document's declaration, attachment, title, and bundle references on Save. Template files and questions are retained; computed bundle lists require YAML editing. Authors must review custom code that refers to a deleted document.
- `attachment_editor.py` powers the field mapping dialog for standalone attachments and attachments on question screens. It reads PDF/DOCX fields using the generator's extraction helpers and patches only changed scalar values or newly mapped fields. The authenticated `/api/attachment-mappings` endpoint checks the source revision before saving. Missing PDF rows are flagged; DOCX's implicit interview-variable context and dynamic mapping directives are explained separately. Complex values remain read-only, with YAML mode available for advanced edits.
- `review_screen.py` groups the review screen a generated interview gets: one entry per question screen, in asking order, with `.revisit` entries for lists, and it decides which attributes a revisit table's `edit:` may name
- `review_screen_sync.py` re-drafts a review screen for an interview that already exists, so one that has drifted from the questions can be brought back in line without hand-editing
- `variable_report.py` drafts a starter DOCX template from the questions an interview already asks, for intakes where the answers are the output and there is no form to start from
- `project_filenames.py` is the one place an uploaded file gets its project name. Docassemble resolves a Playground template reference by stripping every character outside `[A-Za-z0-9-_. ]` out of the name written in the YAML, so a template stored as `demand (1).docx` is looked for as `demand 1.docx` and the interview reports it missing. Uploads are renamed at the door instead, and the stored file, the generated `docx template file:` line and the packaged template all use that one name
- `editor_modules.py` decides what saving a Playground Python module means: which names Docassemble will actually load, whether the source compiles, whether the module can go live immediately, and which projects are waiting on a restart

`review_screen_sync.py` re-drafts a review screen for an interview that already
exists, which the generation path cannot do -- by then the questions live in
YAML, not in the Weaver's field model. It imports ALDashboard's
`review_screen_generator` at runtime (like the linter integration) and
adds three things: it resolves what "the interview" means by walking the
project's include graph in both directions, since review screens usually live in
a `review.yml` that the interviews include rather than the other way round; it
keeps the interview's own `id`, `event` and question text, so the download
screen's "Edit answers" button still resolves; and it replaces the old review
block in place, along with the revisit screens and tables it actually
regenerates, rather than appending a second review screen. What the draft cannot
see it keeps: AssemblyLine declares `plaintiffs`, `courts` and `docket_number` in
a package the include walk does not follow, so lists the file already reviews are
fed back to the generator as object declarations, entries with no counterpart in
the draft are carried over instead of dropped, and a table the draft did not
regenerate stays where it is -- the revisit screen displaying it still needs it. Because re-drafting is a large edit to one part of a file, the endpoint
returns a unified diff alongside the new source and the editor confirms it in a
modal -- what leaves, what arrives -- rather than reopening the whole interview
in a source editor. Applying saves the file and returns to the review block;
"Edit the whole file instead" is there for anyone who wants to hand-edit the
result first.

## Testing

The Weaver has two kinds of test that are currently configured to run on push to
GitHub:

1. Standard unit tests of pure-Python modules
1. Playwright and Axe accessibility audits of the editor on a temporary
   docassemble server

Unit tests can be found in docassemble/ALWeaver/. Filenames begin with `test_`.

The accessibility workflow seeds the fixtures in `.github/fixtures/editor_a11y/`
and runs `.github/scripts/editor_a11y.js`. It audits the loaded interview,
secondary source editors, dialogs, authoring controls, and responsive menus.

In addition, `generator_test.yml` is an interactive Docassemble interview that
will test the `map_raw_to_final_display()` function from
`interview_generator.py`. This is designed for quick in-browser testing.

The variable viewer uses an explicit list of documented Assembly Line configuration
and installed framework settings, plus ALKiln/internal namespaces and known
imported Python typing names, to hide clutter by default. This includes saved-session
filenames/titles and terms-of-use templates. Interview answers, custom `al_*` variables, and document bundles stay
visible. Scalars render as text immediately; only objects/arrays use expandable
rows, with expansion retained across polling. The count follows filtering/search.

The Faker provider is US English, bundled locally in `faker_en_us.js` with its
license. `npm run build:faker` rebuilds it from pinned npm dependencies;
`npm run check:faker` verifies the checked-in bundle matches. No CDN or Python
Faker service is required. Generated people and addresses are cached by decoded
object path for one debug session. Blank states are sampled nationwide; existing
address parts are preserved and ZIPs use the selected state's format. Phone
numbers use Faker's US area/exchange-code datasets rather than arbitrary digits.

## Interview reports and SME wording workbooks

`interview_scan.py` reads an entrypoint and its includes without executing Python
or Mako. Its source locations, definitions, references, named order blocks, and
incomplete-scan warnings feed the persistent variable rail and repository flow
reports. Reachability and unused-variable findings are static hints: imported
Python, template files, dynamic names, and runtime conditions can add uses.
`editor_reports.js` exposes these tools through the Interview menu. Repository
reports use the existing preview/flow renderer and download as a ZIP with an
index and one HTML report per selected entrypoint.

Interview scans and wording workbook preparation, export, review, and apply run
as Celery report jobs. POST requests return 202 with an owner-scoped polling URL;
Redis stores upload payloads separately from status records, expires abandoned
jobs, and retains job status for 24 hours. Results live separately for 15 minutes
and are released after the browser acknowledges receipt; output storage is
limited to 256 MB per account. The worker has a 30-minute soft limit.
The browser renders flow-report HTML in `editor_reports_worker.js`, keeping the
editor responsive. Screenshots, repository report HTML, and edited workbooks
upload in bounded chunks with exact chunk-count and byte-length manifests.
Each account can have four active transfers, using at most 256 MB total.
Transfers expire after two hours and are removed after export or apply. Large interviews
keep every screenshot; capturing them requires leaving the export tab open.
Very tall screens are captured in 10,000-pixel sections stacked on the same
worksheet, avoiding browser canvas limits without dropping screen content.

`text_workbook.py` inventories explicitly supported display text rather than
walking every YAML string. A wording workbook has instructions, one tab per
screen or text block, locked reference cells, yellow editable cells, and hidden
source provenance. The browser captures illustrative PNGs with the existing
screen renderer and the pinned, locally served html2canvas bundle; it does not
run interview scripts. Installed package text and shared YAML aliases are not
editable. Template wording has no independent screen preview. Mako, HTML, and
display directives retain the Dashboard translation tool's green/blue code
highlighting convention.

Import first presents a change review with word-level removals and additions
highlighted beside the original and revised text. Long replacements use bounded
passage highlighting to keep the editor responsive. It checks the workbook schema, complete
row identities, original wording, source revisions, formulas, protected syntax,
and YAML key collisions before computing replacements. Intact expressions may
move within the same control region; control lines cannot move or change.
Edits patch scalar source ranges, preserving surrounding comments and formatting.
A scalar choice is expanded into an explicit label/value pair when its label
changes, so its stored answer stays the same. Apply revalidates the workbook and
review digest, then uses the editor's existing locked, rollback-capable batch
writer. No full-document YAML serialization occurs. Image parts are removed
before parsing an imported XLSX, preventing relationships to files under the
media directory from bypassing the XML expansion limit.

Run `npm run build:report-capture` after changing the pinned html2canvas version.
`npm run check` verifies the committed bundle and license against the installed
package. Focused tests are `test_interview_scan.py`, `test_text_workbook.py`, the
report API tests in `test_editor_api.py`, and the existing JavaScript preview and
flow report tests.

Reports resolve a reusable interview to its unique local `main order` wrapper;
ambiguous wrappers require selecting the standalone file. The scanner expands
named orders and legacy intro aliases and includes standalone mandatory screens.
Reached package screens appear in the wording workbook as locked context, with
the local literal `interview_short_title` editable on the intro tab. Python title
edits replace only the verified string literal using UTF-8 AST coordinates.
Computed titles remain untouched. Package wording is also enforced read-only by
the importer, regardless of spreadsheet protection.

The variable browser defaults to a large view and remembers bottom, tall, right,
or full-window docking. It separates variables, callable declarations, templates,
tables, events, and screens, with local/include scope and usage/error filters.
Details show source links, signatures, and docstrings. Imported callables are
read from available Python source without importing or executing modules;
dynamic exports and inherited methods may not be discoverable. Validation errors
from the open file mark affected declarations red. The results remain static
hints and do not substitute for executing an interview.

## Full-source authoring tools

Full file YAML keeps the existing semantic block outline, cursor-following,
block/visual editor return path, expression editor, preview actions, and durable
source route. Outline jumps now also work in unsaved buffers when the original
block can still be located exactly. Changed or ambiguous blocks require a save
and reparse; navigation never rewrites YAML.

`editor_source_tools.js` connects the saved interview's existing variable and
function catalogs to docassemble's native Ctrl-Space completion provider. The
compact variable sidebar searches those same names and inserts at the source selection.
The catalog is scoped to the active saved interview and its includes, rather
than treating all files in a project as one interview. It is not an analysis of
unsaved Python, and does not choose a parent interview for an included file.

Validate submits the working source through the existing full-source validator.
A source-tools snapshot contains the exact normalized buffer, project, filename,
and diagnostics. Source markers, CSS Highlight underlines, and previous/next
problem navigation only use a snapshot matching that buffer. Edits invalidate
locations immediately, including when a validation response arrives late; undo
back to the validated text restores them. Findings without locations remain in
the existing findings panel. Clicking a located finding while in source mode
keeps that mode. Browsers without CSS Highlights retain markers and navigation.
The adapter uses the upstream bundle's public compartment and EditorView update
listener, avoiding a second copy of CodeMirror's state types. It removes listeners,
markers, and highlights when the editor is disposed.

This is the first source-authoring tranche of #1117. Automatic quick fixes,
a parent-interview context chooser, live unsaved symbol parsing,
a source/runtime split debugger, move-to-include transactions, and deeper test
integration remain future work. The workbench below adds mechanical ID repair,
recipes, and contextual block insertion using the existing revision-aware
patch and saved-runtime boundaries.

### Source workbench and compact variable rail

Source mode shows the block outline on the left and the existing Variables
browser as an inline right sidebar. Names insert at the CodeMirror selection
and are not underlined; a “Click to insert” note explains the behavior. A
collapse/expand button frees editor space and remembers the choice across saves
and reopening the page. Full screen retains the same source-and-variables grid;
narrow screens stack the variables below the editor. Outside source mode, the
Variables command defaults to the right dock and honors saved dock preferences.
All-names results are grouped by symbol type; selecting one type omits redundant
headings. Status badges pair contrasting colors with text labels for errors,
possibly unused/unreachable names, built-ins, and provided catalog symbols.
Results load in batches of 150 as the sidebar scrolls, with a keyboard-operable
Show more fallback. Search always covers the complete catalog.

Source mode embeds the existing Variables and reachability browser beside the
editor, including in F11 full-screen mode. Names insert at the retained source
selection; details retain static definition/reference links and expose the
existing revision-aware project rename preview. Filters and analysis caveats
are collapsed into a compact disclosure. The independent Symbols popup has been
removed. Catalog completions are cleared across file changes and constrained to
the active source editor's context.

The source Tools button uses the application’s standard Bootstrap dropdown,
with a visible caret, keyboard navigation, and normal dismissal behavior. It
opens native dialogs for Changes, Repair block IDs, and Recipes. `/api/source-preview` authenticates the Playground
owner and reads the saved file, but never writes or executes author code.
`editor_source_workbench.py` builds exact diff hunks, mechanical ID repairs,
and example and block insertions at parsed document boundaries. Browser previews are bound to their exact source
snapshot; applying a proposal is an undoable CodeMirror transaction. Saving
still uses the original file revision, including after a preview reports a
server conflict. Source positions sent to the browser use UTF-16 offsets.

Recipes use the installed Playground's configured example hierarchy, including
package-specific catalogs. A searchable disclosure tree stays beside the selected
source, documentation, runnable example link, and plain-text surrounding code.
The adapter supports both the newer `develop.helpers` and older `server` helper
locations. Only selected example blocks are inserted.

The existing Insert block picker is available from the full-YAML block context
menu, Tools menu, and outline insertion gaps. Standard blocks become unsaved,
undoable buffer edits; graphical-only AI/library actions remain in the block
editor. Insertions check the exact snapshot and editor identity before applying,
and top insertion preserves leading comments/directives and separators.

Mechanical ID repairs reuse the existing
range planner, also when missing IDs are warnings; a proposed patch must remain
structurally valid and cannot increase blocking diagnostics. Unsupported source
remains author-owned. Block navigation uses the shared sidebar outline and its
last parsed model. Saving refreshes that outline; edited blocks that cannot be
located reliably show the existing save-to-refresh instruction.
