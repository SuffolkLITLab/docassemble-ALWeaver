# do not pre-load
"""Exercise the bundled next-steps shells as generated interviews use them."""

from pathlib import Path

import pytest
from docx import Document
from docxtpl import DocxTemplate
from jinja2 import Environment, StrictUndefined
from markupsafe import Markup

from .interview_generator import _runtime_next_steps_template


@pytest.mark.parametrize(
    "form_type",
    ["appeal", "existing_case", "letter", "other", "other_form", "starts_case"],
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("qr", [False, True])
def test_next_steps_runtime_headings_and_independent_custom_sections(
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
