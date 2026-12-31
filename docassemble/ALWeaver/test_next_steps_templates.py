# do not pre-load
"""Exercise the bundled next-steps shells as generated interviews use them."""

from pathlib import Path

import pytest
from docx import Document
from docxtpl import DocxTemplate
from jinja2 import Environment, StrictUndefined
from markupsafe import Markup

from .interview_generator import _bake_next_steps_template, _runtime_next_steps_template


@pytest.mark.parametrize(
    "form_type",
    ["appeal", "existing_case", "letter", "other", "other_form", "starts_case"],
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("qr", [False, True])
def test_next_steps_baked_headings_and_independent_custom_sections(
    tmp_path, form_type, enabled, qr
):
    source = Path(__file__).parent / "data/templates" / f"next_steps_{form_type}.docx"
    runtime = Path(
        _bake_next_steps_template(
            str(source),
            {
                "intro_prompt": "Your next steps",
                "next_steps_document_title": "your completed papers",
                "customize_next_steps": enabled,
                "next_steps_help_url": "https://example.org/help" if enabled else "",
                "generate_next_steps_qr_code": qr,
                "custom_next_steps_instructions": {
                    "what_happens_next": "\n".join(
                        f"Check repair record {number}" for number in range(40)
                    ),
                    "what_happens_if_i_win": "Keep the signed order",
                },
            },
        )
    )
    try:
        # Generated documents need no next-step variables at live runtime.
        context = {}
        generated_text = "\n".join(p.text for p in Document(runtime).paragraphs)
        assert (
            "Keep the signed order." in generated_text
            if enabled
            else "Keep the signed order." not in generated_text
        )
        assert "your completed papers" in generated_text
        assert "{{" not in generated_text and "{%" not in generated_text
        document = DocxTemplate(str(runtime))
        environment = Environment(undefined=StrictUndefined, autoescape=True)
        environment.filters["markdown"] = lambda value: value
        document.render(context, jinja_env=environment)
        output = tmp_path / "rendered.docx"
        document.save(output)
        paragraphs = Document(output).paragraphs
        headings = [p for p in paragraphs if p.style.name.startswith("Heading")]
        assert headings[0].style.name == "Heading 1"
        assert headings[0].text == "Your next steps"
        assert all(p.style.name == "Heading 2" for p in headings[1:])
        # Each standard section starts a fresh group. Optional instructions
        # must not chain the section into the following heading.
        for index, paragraph in enumerate(paragraphs):
            if paragraph.style.name.startswith("Heading"):
                assert paragraph.paragraph_format.keep_with_next
            elif paragraph.style.name == "Normal" and paragraph.text:
                assert paragraph.paragraph_format.keep_together
                # The last paragraph can lead into the optional URL or QR.
                if index + 1 < len(paragraphs):
                    following = paragraphs[index + 1]
                    assert paragraph.paragraph_format.keep_with_next is (
                        following.style.name == "Normal"
                        and (bool(following.text) or bool(following.runs))
                    )
        if qr and enabled:
            assert paragraphs[-1].runs and not paragraphs[-1].text
            assert paragraphs[-2].paragraph_format.keep_with_next
        assert any("https://example.org/help" in p.text for p in paragraphs) is enabled
        items = [p for p in paragraphs if p.style.name == "List Paragraph"]
        assert len(items) == (41 if enabled else 0)
        for item in items:
            assert item.paragraph_format.widow_control
            assert item.paragraph_format.keep_with_next is False
            assert item.paragraph_format.keep_together is False
        text = "\n".join(p.text for p in paragraphs)
        assert ("Keep the signed order." in text) is enabled
        assert "{{" not in text and "{%" not in text
        assert "30 days" not in text
    finally:
        runtime.unlink(missing_ok=True)


def test_embedded_qr_and_word_edits_survive_runtime(tmp_path, monkeypatch):
    import qrcode

    encoded_urls = []
    original_make = qrcode.make

    def record_qr_url(value):
        encoded_urls.append(value)
        return original_make(value)

    monkeypatch.setattr(qrcode, "make", record_qr_url)
    source = Path(__file__).parent / "data/templates/next_steps_other.docx"
    runtime = Path(
        _bake_next_steps_template(
            str(source),
            {
                "next_steps_help_url": "https://example.org/help?a=1&b=2",
                "generate_next_steps_qr_code": True,
                "custom_next_steps_instructions": {
                    "what_happens_next": "A & B < C\nSecond line"
                },
            },
        )
    )
    try:
        document = Document(runtime)
        text = "\n".join(p.text for p in document.paragraphs)
        assert "A & B < C." in text
        assert "Second line." in text
        assert "https://example.org/help?a=1&b=2" in text
        assert "qr_code(" not in text
        assert len(document.inline_shapes) == 1
        assert encoded_urls == ["https://example.org/help?a=1&b=2"]
        assert document.inline_shapes[0]._inline.docPr.get("descr") == (
            "QR code for more information: https://example.org/help?a=1&b=2"
        )
        assert "interview." not in text
        assert "al_next_steps_" not in text
        document.add_paragraph("Instructions edited directly in Word.")
        document.save(runtime)
        rendered = DocxTemplate(runtime)
        environment = Environment(undefined=StrictUndefined, autoescape=True)
        rendered.render({}, jinja_env=environment)
        output = tmp_path / "runtime.docx"
        rendered.save(output)
        assert "Instructions edited directly in Word." in [
            p.text for p in Document(output).paragraphs
        ]
        assert len(Document(output).inline_shapes) == 1
    finally:
        runtime.unlink(missing_ok=True)


@pytest.mark.parametrize("literal", ["Bring {{ID}}", "Use {% example %}", "50% {#1}"])
def test_author_text_is_literal_during_live_render(tmp_path, literal):
    source = Path(__file__).parent / "data/templates/next_steps_other.docx"
    baked = Path(
        _bake_next_steps_template(
            str(source),
            {
                "intro_prompt": literal,
                "next_steps_document_title": literal,
                "custom_next_steps_instructions": {"what_happens_next": literal},
            },
        )
    )
    try:
        document = DocxTemplate(baked)
        document.render(
            {}, jinja_env=Environment(undefined=StrictUndefined, autoescape=True)
        )
        output = tmp_path / "literal.docx"
        document.save(output)
        paragraphs = [p.text for p in Document(output).paragraphs]
        assert paragraphs[0] == literal
        assert literal + "." in paragraphs
        assert any("prepared " + literal in p for p in paragraphs)
    finally:
        baked.unlink(missing_ok=True)


def test_custom_request_name_is_available_under_both_template_names(tmp_path):
    source = tmp_path / "purpose.docx"
    document = Document()
    document.add_paragraph(
        "{{ interview.next_steps_document_concept }} / {{ interview.next_steps_document_purpose }}"
    )
    document.save(source)
    baked = Path(
        _bake_next_steps_template(
            str(source), {"next_steps_document_concept": "motion"}
        )
    )
    try:
        assert Document(baked).paragraphs[0].text == "motion / motion"
    finally:
        baked.unlink(missing_ok=True)


@pytest.mark.parametrize(
    "form_type",
    ["appeal", "existing_case", "letter", "other", "other_form", "starts_case"],
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("qr", [False, True])
def test_legacy_next_steps_runtime_headings_and_independent_custom_sections(
    tmp_path, form_type, enabled, qr
):
    source = Path(__file__).parent / "data/templates" / f"next_steps_{form_type}.docx"
    runtime = Path(_runtime_next_steps_template(str(source)))
    try:
        context = {
            "al_next_steps_intro_prompt": "Your next steps",
            "al_next_steps_document_title": "your completed papers",
            "al_next_steps_enabled": enabled,
            "al_next_steps_what_happens_next": "\n".join(
                f"Check repair record {number}" for number in range(40)
            ),
            "al_next_steps_what_can_decision_maker_do": "",
            # This must appear independently of the preceding empty section.
            "al_next_steps_what_happens_if_i_win": "Keep the signed order",
            "al_next_steps_help_url": "https://example.org/help" if enabled else "",
            "al_next_steps_generate_qr_code": qr,
            # Model the paragraph returned by the server's markdown filter.
            "qr_code": lambda *args, **kwargs: Markup(
                "<w:p><w:r><w:drawing/></w:r></w:p>"
            ),
            "fix_punctuation": lambda text: text.rstrip(".") + ".",
        }
        context["showifdef"] = lambda name, default="": context.get(name, default)
        document = DocxTemplate(str(runtime))
        environment = Environment(undefined=StrictUndefined, autoescape=True)
        environment.filters["markdown"] = lambda value: value
        document.render(context, jinja_env=environment)
        output = tmp_path / "rendered.docx"
        document.save(output)
        paragraphs = Document(output).paragraphs
        headings = [p for p in paragraphs if p.style.name.startswith("Heading")]
        assert headings[0].style.name == "Heading 1"
        assert headings[0].text == "Your next steps"
        assert all(p.style.name == "Heading 2" for p in headings[1:])
        # Each standard section starts a fresh group. Optional instructions
        # must not chain the section into the following heading.
        for index, paragraph in enumerate(paragraphs):
            if paragraph.style.name.startswith("Heading"):
                assert paragraph.paragraph_format.keep_with_next
            elif paragraph.style.name == "Normal" and paragraph.text:
                assert paragraph.paragraph_format.keep_together
                # The last paragraph can lead into the optional URL or QR.
                if index + 1 < len(paragraphs):
                    following = paragraphs[index + 1]
                    assert paragraph.paragraph_format.keep_with_next is (
                        following.style.name == "Normal"
                        and (bool(following.text) or bool(following.runs))
                    )
        if qr and enabled:
            assert paragraphs[-1].runs and not paragraphs[-1].text
            assert paragraphs[-2].paragraph_format.keep_with_next
        assert any("https://example.org/help" in p.text for p in paragraphs) is enabled
        items = [p for p in paragraphs if p.style.name == "List Paragraph"]
        assert len(items) == (41 if enabled else 0)
        for item in items:
            assert item.paragraph_format.widow_control
            assert item.paragraph_format.keep_with_next is False
            assert item.paragraph_format.keep_together is False
        text = "\n".join(p.text for p in paragraphs)
        assert ("Keep the signed order." in text) is enabled
        assert "{{" not in text and "{%" not in text
        assert "30 days" not in text
    finally:
        runtime.unlink(missing_ok=True)


def test_missing_customization_uses_standard_text():
    source = Path(__file__).parent / "data/templates/next_steps_other.docx"
    path = Path(
        _bake_next_steps_template(
            str(source),
            {
                "intro_prompt": None,
                "next_steps_document_title": None,
                "custom_next_steps_instructions": None,
            },
        )
    )
    try:
        paragraphs = [p.text for p in Document(path).paragraphs]
        assert paragraphs[0] == "Your next steps"
        assert any("prepared your papers" in text for text in paragraphs)
        assert all("None" not in text for text in paragraphs)
    finally:
        path.unlink(missing_ok=True)
