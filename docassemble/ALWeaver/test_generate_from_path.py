# do not pre-load

import os
import re
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter

from . import interview_generator as interview_generator_module
from .interview_generator import (
    _LocalDAFileAdapter,
    _LocalFile,
    generate_interview_from_path,
    generate_interview_artifacts,
    _rewrite_baked_next_steps_xml,
    _rewrite_next_steps_xml,
    _ensure_unique_question_ids,
    _with_progress_markers,
    _guard_indexed_reference,
)


class TestGenerateInterviewFromPath(unittest.TestCase):
    def test_next_steps_rewrite_handles_expressions_split_across_word_runs(self):
        xml = (
            '<w:document xmlns:w="word"><w:body><w:p>'
            '<w:r><w:t>{% if interview.custom_next_steps_instructions["what_</w:t></w:r>'
            '<w:r><w:t>happens_if_i_win"] %}</w:t></w:r>'
            "</w:p></w:body></w:document>"
        )

        rewritten = _rewrite_next_steps_xml(xml)

        self.assertIn("al_next_steps_what_happens_if_i_win", rewritten)
        self.assertNotIn("interview.custom_next_steps_instructions", rewritten)
        self.assertEqual(rewritten.count("<w:r>"), 2)

    def test_next_steps_baked_rewrite_handles_expressions_split_across_word_runs(self):
        xml = (
            '<w:document xmlns:w="word"><w:body><w:p>'
            "<w:r><w:t>{{p qr_</w:t></w:r>"
            "<w:r><w:t>code(interview.next_steps_help_url) | markdown }}</w:t></w:r>"
            "</w:p></w:body></w:document>"
        )
        rewritten = _rewrite_baked_next_steps_xml(xml)
        self.assertNotIn("markdown", rewritten)
        self.assertEqual(rewritten.count("<w:r>"), 2)

    def _run_dayamlchecker(self, yaml_path: str) -> None:
        from dayamlchecker.yaml_structure import find_errors_from_string

        # Editorial and spelling warnings do not make generated YAML invalid.
        errors = [
            error
            for error in find_errors_from_string(
                Path(yaml_path).read_text(encoding="utf-8"), input_file=yaml_path
            )
            if error.severity.value == "error"
        ]
        details = "\n".join(
            str(getattr(error, "err_str", "") or error).strip() for error in errors
        )
        self.assertFalse(errors, details)

    def test_generate_from_pdf(self):
        pdf_path = (
            Path(__file__).parent / "test/test_petition_to_enforce_sanitary_code.pdf"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(pdf_path),
                output_dir=tmpdir,
                create_package_zip=True,
                include_next_steps=False,
                field_definitions=[
                    {
                        "field": "custom_text",
                        "label": "Custom text",
                        "datatype": "text",
                        "default": "Example",
                    },
                    {
                        "field": "skipped_field",
                        "datatype": "skip",
                        "value": "'skipped'",
                    },
                    {
                        "field": "computed_field",
                        "datatype": "code",
                        "value": "'computed'",
                    },
                ],
            )
            self.assertTrue(result.yaml_path)
            self.assertTrue(os.path.exists(result.yaml_path))
            self._run_dayamlchecker(result.yaml_path)
            self.assertTrue(result.package_zip_path)
            self.assertTrue(os.path.exists(result.package_zip_path))

    def test_save_answers_only_omits_skipped_and_code_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "survey.pdf")
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            with open(pdf_path, "wb") as pdf_handle:
                writer.write(pdf_handle)
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_download_screen=False,
                include_next_steps=False,
                field_definitions=[
                    {
                        "field": "survey_answer",
                        "label": "Survey answer",
                        "datatype": "text",
                    },
                    {
                        "field": "signature_answer",
                        "label": "Signature",
                        "datatype": "signature",
                    },
                    {
                        "field": "omitted_answer",
                        "datatype": "skip",
                        "value": "'internal'",
                    },
                    {
                        "field": "computed_answer",
                        "datatype": "code",
                        "value": "'computed'",
                    },
                ],
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        input_fields_block = yaml_text.split("variable name: input_fields_dict", 1)[
            1
        ].split("---", 1)[0]
        self.assertIn('"survey_answer": showifdef("survey_answer")', input_fields_block)
        self.assertIn(
            '"signature_answer": showifdef("signature_answer")', input_fields_block
        )
        self.assertNotIn("omitted_answer", input_fields_block)
        self.assertNotIn("computed_answer", input_fields_block)

    def test_save_answers_only_with_only_skipped_and_code_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "survey.pdf")
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            with open(pdf_path, "wb") as pdf_handle:
                writer.write(pdf_handle)
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_download_screen=False,
                include_next_steps=False,
                field_definitions=[
                    {
                        "field": "omitted_answer",
                        "datatype": "skip",
                        "value": "'internal'",
                    },
                    {
                        "field": "computed_answer",
                        "datatype": "code",
                        "value": "'computed'",
                    },
                ],
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self._run_dayamlchecker(result.yaml_path)

        input_fields_block = yaml_text.split("variable name: input_fields_dict", 1)[
            1
        ].split("---", 1)[0]
        self.assertNotIn("omitted_answer", input_fields_block)
        self.assertNotIn("computed_answer", input_fields_block)
        self.assertIn("{}", input_fields_block)

    def test_a_choice_field_without_choices_is_written_as_text(self):
        pdf_path = (
            Path(__file__).parent / "test/test_petition_to_enforce_sanitary_code.pdf"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(pdf_path),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                field_definitions=[
                    {"field": "fee_choice", "label": "Fee", "datatype": "radio"}
                ],
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self._run_dayamlchecker(result.yaml_path)
        entry = yaml_text.split('"Fee": fee_choice', 1)[1].split("\n  - ", 1)[0]
        self.assertNotIn("radio", entry.split("---", 1)[0])

    def test_github_user_is_written_only_when_set_and_is_escaped(self):
        """A blank github_user must not override AssemblyLine's own default,
        and free text must stay a valid Python string literal."""
        pdf_path = (
            Path(__file__).parent / "test/test_petition_to_enforce_sanitary_code.pdf"
        )

        def generated_yaml(github_user):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = generate_interview_from_path(
                    str(pdf_path),
                    output_dir=tmpdir,
                    create_package_zip=False,
                    include_next_steps=False,
                    interview_overrides={"github_user": github_user},
                )
                return Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertNotIn("github_user", generated_yaml("  "))
        self.assertIn(
            """  github_user = "O'Brien\\\\Legal"\n""",
            generated_yaml(" O'Brien\\Legal "),
        )

    def test_unfillable_pdf_reports_limited_extraction(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "unfillable.pdf")
            writer = PdfWriter()
            writer.add_blank_page(width=612, height=792)
            with open(pdf_path, "wb") as stream:
                writer.write(stream)

            result = generate_interview_from_path(
                pdf_path,
                output_dir=os.path.join(tmpdir, "generated"),
                create_package_zip=False,
                include_next_steps=False,
            )

        self.assertTrue(
            any(
                "No fillable PDF fields were detected" in warning
                for warning in result.warnings
            )
        )

    def test_cross_template_type_guess_mismatch_is_returned_as_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            text_path = _build_pdf_with_typed_field(
                os.path.join(tmpdir, "form_text.pdf"), "shared_answer", "/Tx"
            )
            checkbox_path = _build_pdf_with_typed_field(
                os.path.join(tmpdir, "form_checkbox.pdf"),
                "shared_answer",
                "/Btn",
            )
            result = generate_interview_from_path(
                text_path,
                additional_templates=[checkbox_path],
                output_dir=os.path.join(tmpdir, "output"),
                create_package_zip=False,
                include_next_steps=False,
            )

            self.assertEqual(len(result.warnings), 1)
            warning = result.warnings[0]
            self.assertIn("shared_answer", warning)
            self.assertIn("form_text.pdf (text)", warning)
            self.assertIn("form_checkbox.pdf (yesno)", warning)
            self.assertIn("rename one field", warning)

    def test_a_template_name_with_punctuation_is_renamed_everywhere(self):
        """https://github.com/SuffolkLITLab/docassemble-ALWeaver/issues/1059

        Docassemble strips everything outside ``[A-Za-z0-9-_. ]`` out of a
        Playground template reference before looking the file up, so a
        ``docx template file:`` line naming ``... (1).docx`` goes looking for
        ``... 1.docx`` and reports the template missing. The generated YAML,
        the reported template names and the packaged file all have to agree on
        a name that survives that.
        """
        # Docassemble's own stripping, from `package_template_filename` in
        # `docassemble.base.functions`.
        docassemble_strip = re.compile(r"[^A-Za-z0-9\-\_\. ]")
        uploaded_name = "93A_demand_letter_sample-labeled-highlighted (1).docx"
        source = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        with tempfile.TemporaryDirectory() as tmpdir:
            upload_dir = os.path.join(tmpdir, "upload")
            output_dir = os.path.join(tmpdir, "output")
            os.makedirs(upload_dir)
            os.makedirs(output_dir)
            uploaded_path = os.path.join(upload_dir, uploaded_name)
            shutil.copyfile(source, uploaded_path)

            result = generate_interview_from_path(
                uploaded_path,
                output_dir=output_dir,
                create_package_zip=True,
                include_next_steps=False,
            )

            expected_name = "93A_demand_letter_sample-labeled-highlighted_1.docx"
            self.assertEqual(list(result.template_names), [expected_name])

            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            referenced = re.findall(
                r"(?m)^\s*docx template file:\s*(.+?)\s*$", yaml_text
            )
            self.assertEqual(referenced, [expected_name])
            # The reference has to mean the same file after Docassemble is done
            # with it, or the interview reports the template as missing.
            self.assertEqual(docassemble_strip.sub("", referenced[0]), expected_name)

            with zipfile.ZipFile(result.package_zip_path) as archive:
                templates = [
                    os.path.basename(name)
                    for name in archive.namelist()
                    if "/data/templates/" in name and name.endswith(".docx")
                ]
            self.assertEqual(templates, [expected_name])

    def test_ensure_unique_question_ids(self):
        sample = """---
id: Duplicate title
question: |
  First
---
id: Duplicate title
question: |
  Second
---
id: Duplicate title
question: |
  Third
"""
        fixed = _ensure_unique_question_ids(sample)
        self.assertIn("id: Duplicate title\n", fixed)
        self.assertIn("id: Duplicate title 2\n", fixed)
        self.assertIn("id: Duplicate title 3\n", fixed)

    def test_docx_dictionary_lookups_are_declared_and_valid(self):
        """Keys with spaces or curly quotes once produced `x[ ]` in the order block."""
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "inspection_letter.docx")
            document = docx.Document()
            document.add_paragraph('{{ inspector_information["Address Line 1"] }}')
            document.add_paragraph("{{ inspector_information[‘Zip’] }}")
            document.add_paragraph("{{ fees['Filing fee'].amount }}")
            document.save(docx_path)

            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertNotIn("[ ]", yaml_text)
        self.assertIn("inspector_information['Address Line 1']", yaml_text)
        self.assertIn("inspector_information['Zip']", yaml_text)
        self.assertIn(
            "- inspector_information: DADict.using(auto_gather=False,gathered=True)",
            yaml_text,
        )
        self.assertIn(
            "- fees: DADict.using(object_type=DAObject,auto_gather=False,gathered=True)",
            yaml_text,
        )
        self.assertNotIn("inspector_information.name", yaml_text)
        self._run_dayamlchecker_text(yaml_text)

    def test_docx_list_attributes_get_a_complete_attribute_block(self):
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "children_summary.docx")
            document = docx.Document()
            document.add_paragraph("{%p for child in children %}")
            document.add_paragraph("{{ child.name.full() }}")
            document.add_paragraph("{{ child.birthdate }}")
            document.add_paragraph("{{ child.school }}")
            document.add_paragraph("{{ child.signature }}")
            document.add_paragraph("{%p endfor %}")
            document.add_paragraph("{{ favorite_color }}")
            document.save(docx_path)

            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn(
            "- children: ALPeopleList.using(ask_number=True,"
            "complete_attribute='complete')",
            yaml_text,
        )
        self.assertIn(
            "id: children item is complete\ncode: |\n"
            "  children[i].name.first\n"
            "  children[i].birthdate\n"
            "  children[i].school\n"
            "  children[i].complete = True",
            yaml_text,
        )
        self.assertIn(
            "question: |\n  About the ${ ordinal(i) } child\nfields:\n"
            '  - "School": children[i].school\n',
            yaml_text,
        )
        # `i` only exists while a list item is being asked about. Anywhere else
        # it is a NameError when the interview runs.
        blocks = yaml_text.split("\n---\n")
        index_blocks = [block for block in blocks if "[i]" in block]
        self.assertFalse(
            [
                block
                for block in index_blocks
                if "mandatory: True" in block
                or "signature_fields" in block
                or "favorite_color" in block
            ]
        )
        self.assertIn("children[0].signature", yaml_text)
        # The per-item question asks the first child too, so the first
        # child's school isn't asked before the interview asks about children
        self.assertNotIn("children[0].school", yaml_text)
        self.assertNotIn("children[0].birthdate", yaml_text)
        self.assertIn("favorite_color", yaml_text)
        self._run_dayamlchecker_text(yaml_text)

    def test_an_existing_complete_attribute_stays_part_of_the_rule(self):
        from .interview_generator import (
            _ListCompletionSpec,
            _PersonObjectSpec,
            _configure_list_completions,
        )

        objects, active = _configure_list_completions(
            [
                _PersonObjectSpec(
                    "children", "ALPeopleList", {"complete_attribute": "name.first"}
                )
            ],
            [_ListCompletionSpec("children", ("birthdate", "school"))],
        )

        self.assertEqual(objects[0].params["complete_attribute"], "complete")
        self.assertEqual(active[0].attributes, ("name.first", "birthdate", "school"))

    def test_loop_hints_skip_nested_collections(self):
        from .interview_generator import get_docx_loop_attribute_hints

        hints = get_docx_loop_attribute_hints(
            "{%p for child in children %}{{ child.school }}"
            "{%p for grade in child.grades %}{{ grade }}{%p endfor %}"
            "{{ children[0].nickname }}{%p endfor %}"
        )

        self.assertEqual(hints, {"children": ["school"]})

    def test_looped_list_that_is_not_people_keeps_its_first_item(self):
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "assets.docx")
            document = docx.Document()
            document.add_paragraph("{%p for asset in assets %}")
            document.add_paragraph("{{ asset.description }}")
            document.add_paragraph("{{ asset.value }}")
            document.add_paragraph("{%p endfor %}")
            document.save(docx_path)

            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertNotIn("assets[i]", yaml_text)
        self.assertNotIn("id: assets item is complete", yaml_text)

    def test_position_specific_docx_attributes_do_not_apply_to_every_item(self):
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "different_child_fields.docx")
            document = docx.Document()
            document.add_paragraph("{{ children[0].school }}")
            document.add_paragraph("{{ children[1].name.first }}")
            document.save(docx_path)

            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertNotIn("id: children item is complete", yaml_text)
        self.assertNotIn("children[i].school", yaml_text)
        self.assertNotIn("complete_attribute='complete'", yaml_text)

    def test_one_docx_list_attribute_keeps_the_standard_completion_rule(self):
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "children_names.docx")
            document = docx.Document()
            document.add_paragraph("{{ children[0].name.full() }}")
            document.save(docx_path)

            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertNotIn("id: children item is complete", yaml_text)
        self.assertNotIn("complete_attribute='complete'", yaml_text)

    def _run_dayamlchecker_text(self, yaml_text: str) -> None:
        from dayamlchecker.yaml_structure import find_errors_from_string

        errors = [
            str(getattr(error, "err_str", "") or error).strip()
            for error in find_errors_from_string(yaml_text, input_file="generated.yml")
            if error.severity.value == "error"
        ]
        # The publishing metadata only comes from the LLM drafting step
        errors = [error for error in errors if "CourtFormsOnline" not in error]
        self.assertFalse(errors, "\n".join(errors))

    def test_generate_from_docx(self):
        docx_path = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(docx_path),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                interview_overrides={
                    "state": "MA",
                    "jurisdiction": "NAM-US-US+MA",
                    "intro_prompt": "A person's interview",
                },
                field_definitions=[
                    {
                        "field": "custom_text",
                        "label": "Custom text",
                        "datatype": "text",
                        "default": "Example",
                    }
                ],
            )
            self.assertTrue(result.yaml_path)
            self.assertTrue(os.path.exists(result.yaml_path))
            # Ensure built-in fields that Weaver references (and/or adds to review screens)
            # are included in the interview order block so they are actually asked.
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self.assertIn("id: interview_order_", yaml_text)
            self.assertIn("users.gather()", yaml_text)
            self.assertIn("docket_number", yaml_text)
            # This specific DOCX template includes a reference to users[1].email.
            # Ensure it shows up in the interview order so the generated interview
            # actually collects it, guarded so a lone user isn't forced to add a
            # second one just to get past the order block.
            self.assertIn("if users.number() > 1:\n    users[1].email", yaml_text)
            # Deterministic generation guards.
            self.assertIn("id: edit users", yaml_text)
            self.assertIn("docassemble.MassAccess:massaccess.yml", yaml_text)
            self.assertRegex(
                yaml_text,
                r"(?m)^  LIST_topics:\s*$\n\s+-\s+\".+\"",
            )
            self.assertRegex(yaml_text, r"(?m)^  jurisdiction:\s+\".+\"$")
            self.assertRegex(
                yaml_text,
                r"(?m)^  landing_page_url:\s*>-\s*$\n\s+https?://",
            )
            self.assertRegex(yaml_text, r"(?m)^sections:\n(?:\s+- .+\n)+")
            self.assertRegex(yaml_text, r'(?m)^  nav\.set_section\("[-a-z_]+"\)$')
            self.assertFalse(yaml_text.lstrip().startswith("---\n\n---"))
            self.assertIn(
                "template: interview_short_title\ncontent: |\n"
                "  A person's interview",
                yaml_text,
            )
            self.assertNotIn("interview_short_title =", yaml_text)
            self.assertIn("label=word('Edit answers')", yaml_text)
            self.assertIn(
                "template: test_docx_no_pdf_field_names_attachment_title\n"
                "content: |\n"
                "  Test docx no pdf field names",
                yaml_text,
            )
            self.assertIn(
                "template: al_user_bundle_title\n"
                "content: |\n"
                "  All forms to download for your records",
                yaml_text,
            )
            self.assertIn(
                "template: al_court_bundle_title\n"
                "content: |\n"
                "  All forms to deliver to court",
                yaml_text,
            )
            self.assertRegex(
                yaml_text,
                r"ALDocument\.using\([^\n]*title=str\(test_docx_no_pdf_field_names_attachment_title\)",
            )
            self.assertRegex(
                yaml_text,
                r"ALDocumentBundle\.using\([^\n]*title=str\(al_user_bundle_title\)",
            )
            self.assertNotIn("template: al_user_bundle.title", yaml_text)
            self.assertNotIn(
                "template: test_docx_no_pdf_field_names_attachment.title", yaml_text
            )
            self._run_dayamlchecker(result.yaml_path)

    def test_generate_from_docx_uses_exact_name_for_temp_paths(self):
        docx_path = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        temp_input_path = None
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as temp_handle:
            temp_handle.write(docx_path.read_bytes())
            temp_input_path = temp_handle.name
        try:
            with tempfile.TemporaryDirectory() as outdir:
                result = generate_interview_from_path(
                    temp_input_path,
                    output_dir=outdir,
                    exact_name=docx_path.name,
                    create_package_zip=False,
                    include_next_steps=False,
                )
                self.assertEqual(
                    os.path.basename(result.yaml_path),
                    "test_docx_no_pdf_field_names.yml",
                )
                yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
                self.assertIn("test_docx_no_pdf_field_names_attachment", yaml_text)
                self.assertNotIn(Path(temp_input_path).stem, yaml_text)
        finally:
            if temp_input_path and os.path.exists(temp_input_path):
                os.remove(temp_input_path)

    def test_deterministic_package_contains_expected_files_including_next_steps(self):
        docx_path = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(docx_path),
                output_dir=tmpdir,
                create_package_zip=True,
                include_next_steps=True,
                interview_overrides={
                    "state": "MA",
                    "next_steps_document_title": "completed request",
                    "custom_next_steps_instructions": {
                        "what_happens_next": "Contact the clerk for a hearing date",
                    },
                    "jurisdiction": "NAM-US-US+MA",
                },
            )
            self.assertTrue(result.package_zip_path)
            self.assertTrue(os.path.exists(result.package_zip_path))
            with zipfile.ZipFile(result.package_zip_path) as package_zip:
                names = package_zip.namelist()

            self.assertTrue(
                any(
                    name.endswith("/data/questions/test_docx_no_pdf_field_names.yml")
                    for name in names
                )
            )
            self.assertEqual(len(result.template_paths), 1)
            runtime_template = Path(result.template_paths[0])
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self.assertIn(
                "title=str(test_docx_no_pdf_field_names_Post_interview_instructions_title)",
                yaml_text,
            )
            self.assertIn(
                "template: test_docx_no_pdf_field_names_Post_interview_instructions_title",
                yaml_text,
            )
            self.assertTrue(runtime_template.exists())
            with zipfile.ZipFile(runtime_template) as generated_docx:
                document_xml = generated_docx.read("word/document.xml").decode("utf-8")
            with zipfile.ZipFile(result.package_zip_path) as package_zip:
                packaged_name = next(
                    name
                    for name in names
                    if name.endswith(
                        "/data/templates/test_docx_no_pdf_field_names_next_steps.docx"
                    )
                )
                self.assertEqual(
                    package_zip.read(packaged_name), runtime_template.read_bytes()
                )
            self.assertIn("completed request", document_xml)
            self.assertIn("Contact the clerk for a hearing date.", document_xml)
            self.assertNotIn("Contact the clerk for a hearing date", yaml_text)
            self.assertNotIn("al_next_steps_", document_xml)
            self.assertNotIn("interview.custom_next_steps_instructions", document_xml)
            self.assertNotIn("id: alweaver assemblyline settings", yaml_text)
            self.assertIn("al_next_steps_enabled = True", yaml_text)
            self.assertTrue(
                any(
                    name.endswith("/data/templates/test_docx_no_pdf_field_names.docx")
                    for name in names
                )
            )
            self.assertTrue(
                any(
                    name.endswith(
                        "/data/templates/test_docx_no_pdf_field_names_next_steps.docx"
                    )
                    for name in names
                )
            )

    def test_generate_interview_artifacts_assigns_next_steps_when_missing(self):
        class MinimalInterview:
            def __init__(self):
                self.interview_label = "my_interview"
                self.package_title = "MyInterview"
                self.include_next_steps = True
                self.uploaded_templates = [uploaded_template]
                self.author = ""

            def package_info(self):
                return {}

            def draft_screen_order(self):
                return []

        uploaded_template = _LocalFile("/nowhere/uploaded-template.pdf")
        interview = MinimalInterview()

        with tempfile.TemporaryDirectory() as tmpdir:
            yaml_output = _LocalDAFileAdapter(os.path.join(tmpdir, "my_interview.yml"))
            package_output = _LocalDAFileAdapter(os.path.join(tmpdir, "package.zip"))

            def _fake_assign(interview_obj):
                interview_obj.instructions = "generated-next-steps"

            with (
                patch.object(
                    interview_generator_module,
                    "_render_interview_yaml",
                    return_value="metadata:\n  title: test\n",
                ),
                patch.object(
                    interview_generator_module,
                    "_assign_next_steps_template",
                    side_effect=_fake_assign,
                ) as assign_patch,
                patch.object(
                    interview_generator_module,
                    "create_package_zip",
                    return_value=package_output,
                ) as package_patch,
            ):
                generate_interview_artifacts(
                    interview=interview,
                    include_download_screen=True,
                    create_package_archive=True,
                    yaml_output_file=yaml_output,
                    package_output_file=package_output,
                )

            assign_patch.assert_called_once_with(interview)
            package_patch.assert_called_once()
            folders_and_files = package_patch.call_args.args[3]
            self.assertEqual(
                folders_and_files["templates"],
                ["generated-next-steps", uploaded_template],
            )

    def test_progress_markers_climb_across_the_whole_interview(self):
        """Progress used to stall around 66% because the step size was too small."""
        entries = [("screen_%d" % index, True) for index in range(18)]
        entries.insert(0, ('nav.set_section("people")', False))
        lines = _with_progress_markers(entries)

        values = [
            int(line[len("set_progress(") : -1])
            for line in lines
            if line.startswith("set_progress(")
        ]
        self.assertEqual(values, sorted(set(values)), "must climb, never repeat")
        self.assertGreaterEqual(values[-1], 70)
        self.assertLessEqual(values[-1], 90)
        # A marker always introduces a screen; it never trails the block.
        self.assertFalse(lines[-1].startswith("set_progress("))

        # Interviews too short to have meaningful steps get no markers at all.
        self.assertEqual(
            [line for line in _with_progress_markers([("a", True), ("b", True)])],
            ["a", "b"],
        )

    def test_review_screen_follows_the_order_the_questions_are_asked(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(
                    Path(__file__).parent
                    / "test/test_petition_to_enforce_sanitary_code.pdf"
                ),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        asked = re.findall(r'(?m)^  - "[^"]*": (\w+)$', yaml_text)
        self.assertGreater(len(asked), 5, "expected several question screen fields")
        reviewed = re.findall(r"(?m)^  - Edit: (\w+)$", yaml_text)
        # Every reviewed field that is asked on a screen must keep its position.
        self.assertEqual(
            [name for name in reviewed if name in asked],
            [name for name in asked if name in reviewed],
        )

        # Signatures and the signature date belong to the signature flow, not to
        # a review screen "Edit" link -- but the date is still gathered.
        self.assertNotIn("- Edit: signature_date", yaml_text)
        self.assertIn("\n  signature_date\n", yaml_text)

    def test_review_screen_groups_a_screens_fields_into_one_entry(self):
        """One entry per question, not one per variable. See #865."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(
                    Path(__file__).parent
                    / "test/test_petition_to_enforce_sanitary_code.pdf"
                ),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        review = yaml_text.split("\nreview:", 1)[1].split("\n---", 1)[0]
        entries = re.findall(r"(?m)^  - Edit: (\S+)$", review)
        reviewed_values = re.findall(r"(?m)^      [^%*].*: \$\{ (.+) \}$", review)

        # Several variables share one entry, which is the whole point of #865.
        values_per_entry = [
            len(re.findall(r"(?m)^      [^%*].*: \$\{ (.+) \}$", entry))
            for entry in review.split("\n  - Edit: ")[1:]
        ]
        self.assertTrue(any(count > 1 for count in values_per_entry))
        # Every entry has a bold heading and at least one value or a list loop.
        self.assertEqual(review.count("    button: |"), len(entries))
        self.assertEqual(
            len(re.findall(r"(?m)^      \*\*.+\*\*$", review)), len(entries)
        )

        # Nothing in the recap may send the user back into the interview just
        # for reading it: every value is either showifdef() or guarded.
        for value in reviewed_values:
            self.assertTrue(
                value.startswith("showifdef(") or " if defined(" in value,
                f"{value!r} would force a variable to be defined",
            )

        # Lists keep their own revisit entry rather than being folded into a
        # screen, because "Edit" has to reach the whole list.
        self.assertIn("users.revisit", entries)
        self.assertIn("plaintiffs.revisit", entries)

    def test_a_review_table_never_forces_a_signature(self):
        """Editing a row used to march the user through a signature pad. #482"""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(
                    Path(__file__).parent
                    / "test/test_petition_to_enforce_sanitary_code.pdf"
                ),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        table = yaml_text.split("table: plaintiffs.table", 1)[1].split("\n---", 1)[0]
        edits = table.split("edit:", 1)[1]
        self.assertNotIn("- signature\n", edits)
        # The attributes the interview really does ask about are still editable.
        self.assertIn("- name.first\n", edits)
        self.assertIn("- phone_number\n", edits)
        # The signature is still shown in the table, just not demanded.
        self.assertIn("row_item.signature", table)

    def test_generated_yaml_has_no_leading_or_trailing_blank_lines(self):
        """Mako's control-flow lines used to leave blank lines wrapping the file."""
        for source in (
            "test/test_docx_no_pdf_field_names.docx",
            "test/test_petition_to_enforce_sanitary_code.pdf",
        ):
            with self.subTest(source=source):
                with tempfile.TemporaryDirectory() as tmpdir:
                    result = generate_interview_from_path(
                        str(Path(__file__).parent / source),
                        output_dir=tmpdir,
                        create_package_zip=False,
                        include_next_steps=False,
                    )
                    yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
                self.assertTrue(yaml_text.startswith("---\n"), repr(yaml_text[:40]))
                self.assertFalse(yaml_text.endswith("\n\n"), repr(yaml_text[-40:]))
                self.assertTrue(yaml_text.endswith("\n"))
                # No runs of blank lines anywhere in the file either.
                self.assertNotIn("\n\n\n", yaml_text)

    def test_attachment_comment_sits_in_the_block_it_describes(self):
        """The `i` placeholder comment documents the attachment, not the bundle title."""
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        marker = "# Each attachment defines a key in an ALDocument."
        self.assertEqual(yaml_text.count(marker), 1)
        comment_start = yaml_text.index(marker)
        # The nearest `---` above the comment must be the one that opens the
        # attachment block, and nothing but comment lines may sit between them.
        separator = yaml_text.rindex("\n---\n", 0, comment_start)
        between = yaml_text[separator + len("\n---\n") : comment_start]
        self.assertEqual(between.strip(), "")
        after = yaml_text[comment_start:].split("\n")
        self.assertEqual(
            [line for line in after[:5] if not line.startswith("#")][0],
            "attachment:",
        )

    def test_every_gathered_object_has_an_objects_block(self):
        """Anything the interview treats as an object needs a declaration to match."""
        # AssemblyLine declares and configures these itself; re-declaring them
        # would clobber its own setup.
        al_provided = {
            "users",
            "other_parties",
            "children",
            "courts",
            "trial_court",
            "plaintiffs",
            "defendants",
            "petitioners",
            "respondents",
            "witnesses",
            "docket_numbers",
            "case_numbers",
            "al_user_bundle",
            "al_court_bundle",
            "al_recipient_bundle",
            "nav",
        }
        for source in (
            "test/test_petition_to_enforce_sanitary_code.pdf",
            "test/test_docx_no_pdf_field_names.docx",
            "test/unmap_suffixes.docx",
        ):
            with self.subTest(source=source):
                with tempfile.TemporaryDirectory() as tmpdir:
                    result = generate_interview_from_path(
                        str(Path(__file__).parent / source),
                        output_dir=tmpdir,
                        create_package_zip=False,
                        include_next_steps=False,
                    )
                    yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

                declared = set(re.findall(r"(?m)^  - (\w+):", yaml_text))
                order_block = yaml_text.split("id: interview_order_", 1)[1].split(
                    "\n---\n", 1
                )[0]
                referenced = set(
                    re.findall(
                        r"(?m)^  (\w+)(?:\.gather\(\)|\[\d+\]|\.\w)", order_block
                    )
                )
                undeclared = referenced - declared - al_provided
                self.assertEqual(undeclared, set(), f"undeclared in {source}")

        # The sanitary-code PDF is the concrete case that used to slip through:
        # `my_user` was gathered but never declared. `some_identifier_mail` is
        # the opposite case -- a name ending in `mail` is not a person, so it
        # stays a plain field and no object is invented for it.
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(
                    Path(__file__).parent
                    / "test/test_petition_to_enforce_sanitary_code.pdf"
                ),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn("  - my_user: ALPeopleList", yaml_text)
        self.assertNotIn("some_identifier_mail:", yaml_text)
        self.assertIn(
            '"some_identifier_mail_address_address": ${ some_identifier_mail_address_address }',
            yaml_text,
        )
        # `inspector_name` is a plain text field, so there is no `inspector` list.
        self.assertNotIn("  - inspector:", yaml_text)

    def test_custom_frontend_sections_respected(self):
        docx_path = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(docx_path),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                interview_overrides={
                    "enable_navigation": True,
                    "sections": [
                        {"key": "intro", "value": "Start Here"},
                        {"key": "details", "value": "Your Details"},
                        {"key": "finish", "value": "Finish Up"},
                    ],
                },
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self.assertIn("  - intro: Start Here", yaml_text)
            self.assertIn("  - details: Your Details", yaml_text)
            self.assertIn("  - finish: Finish Up", yaml_text)

    def test_navigation_can_be_disabled(self):
        docx_path = Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx"
        with tempfile.TemporaryDirectory() as tmpdir:
            result = generate_interview_from_path(
                str(docx_path),
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                interview_overrides={
                    "enable_navigation": False,
                },
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            self.assertNotIn('nav.set_section("', yaml_text)


if __name__ == "__main__":
    unittest.main()


class TestGuardIndexedReference(unittest.TestCase):
    KNOWN_LISTS = {"users", "other_parties"}

    def test_second_item_gets_a_guard(self):
        self.assertEqual(
            _guard_indexed_reference("users[1].email", self.KNOWN_LISTS),
            "if users.number() > 1:\n  users[1].email",
        )
        self.assertEqual(
            _guard_indexed_reference("users[2].address.address", self.KNOWN_LISTS),
            "if users.number() > 2:\n  users[2].address.address",
        )

    def test_first_item_is_left_alone(self):
        for line in ("users[0].email", "users.gather()", "docket_number"):
            with self.subTest(line=line):
                self.assertEqual(_guard_indexed_reference(line, self.KNOWN_LISTS), line)

    def test_unknown_lists_are_left_alone(self):
        """We can only call `.number()` on something we know is a list."""
        self.assertEqual(
            _guard_indexed_reference("previous_names[1].first", self.KNOWN_LISTS),
            "previous_names[1].first",
        )


def _build_pdf_with_fields(pdf_path: str, field_names) -> str:
    """Write a one-page PDF carrying exactly these AcroForm fields.

    Each entry is a field name for a text field, or a `(name, "/Btn")` pair
    for a checkbox.
    """
    import pikepdf

    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    fields = []
    top = 730
    for entry in field_names:
        field_name, field_type = entry if isinstance(entry, tuple) else (entry, "/Tx")
        fields.append(
            pdf.make_indirect(
                pikepdf.Dictionary(
                    FT=pikepdf.Name(field_type),
                    T=pikepdf.String(field_name),
                    Ff=0,
                    Type=pikepdf.Name("/Annot"),
                    Subtype=pikepdf.Name("/Widget"),
                    Rect=pikepdf.Array([50, top, 300, top + 16]),
                    F=4,
                    DA=pikepdf.String("/Helv 0 Tf 0 g"),
                )
            )
        )
        top -= 22
    page.Annots = pikepdf.Array(fields)
    pdf.Root.AcroForm = pdf.make_indirect(
        pikepdf.Dictionary(
            Fields=pikepdf.Array(fields),
            DA=pikepdf.String("/Helv 0 Tf 0 g"),
            NeedAppearances=True,
        )
    )
    pdf.save(pdf_path)
    return pdf_path


def _build_pdf_with_typed_field(pdf_path: str, field_name: str, pdf_type: str) -> str:
    """Write one AcroForm field with the supplied PDF field type."""
    import pikepdf

    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    field = pdf.make_indirect(
        pikepdf.Dictionary(
            FT=pikepdf.Name(pdf_type),
            T=pikepdf.String(field_name),
            Ff=0,
            Type=pikepdf.Name("/Annot"),
            Subtype=pikepdf.Name("/Widget"),
            Rect=pikepdf.Array([50, 700, 300, 716]),
            F=4,
            DA=pikepdf.String("/Helv 0 Tf 0 g"),
        )
    )
    page.Annots = pikepdf.Array([field])
    pdf.Root.AcroForm = pdf.make_indirect(
        pikepdf.Dictionary(
            Fields=pikepdf.Array([field]),
            DA=pikepdf.String("/Helv 0 Tf 0 g"),
            NeedAppearances=True,
        )
    )
    pdf.save(pdf_path)
    return pdf_path


class _TestAutoDraftBase(unittest.TestCase):
    """Shared helpers for automatic-draft regression tests."""

    def _generate(self, field_names, **options):
        """Build a one-page PDF with these field names and draft an interview."""
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "auto_draft.pdf"), field_names
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                **options,
            )
            return result, Path(result.yaml_path).read_text(encoding="utf-8")


class TestAutoDraftFinalScreen(_TestAutoDraftBase):
    def test_download_does_not_require_a_user_missing_from_the_form(self):
        from .editor_utils import parse_interview_yaml

        _result, source = self._generate(["rent_amount"])
        model = parse_interview_yaml(source)
        order = next(
            block["data"]["code"]
            for block in model["blocks"]
            if block["index"] in model["order_blocks"]
        )
        download = next(
            block["data"]["subquestion"]
            for block in model["blocks"]
            if str(block["data"].get("id", "")).startswith("download ")
        )

        self.assertIn("rent_amount", order)
        self.assertNotIn("users.gather()", order)
        self.assertIn('% if defined("users[0]"):', download)
        self.assertIn("Thank you ${ users }.", download)
        self.assertIn("Thank you. Your form is ready", download)

        _result, source = self._generate(["users1_name_first", "rent_amount"])
        model = parse_interview_yaml(source)
        order = next(
            block["data"]["code"]
            for block in model["blocks"]
            if block["index"] in model["order_blocks"]
        )
        self.assertIn("users.gather()", order)

    def test_final_download_sets_progress_to_100_first(self):
        """The default single order reaches the download after all questions."""
        _result, yaml_text = self._generate(["users1_name_first", "rent_amount"])
        from .editor_utils import parse_interview_yaml

        model = parse_interview_yaml(yaml_text)
        orders = [
            b["data"] for b in model["blocks"] if b["index"] in model["order_blocks"]
        ]
        self.assertEqual(len(orders), 1)
        self.assertTrue(orders[0]["mandatory"])
        main_order = orders[0]["code"]
        self.assertLess(
            main_order.index("al_intro_screen"), main_order.index("rent_amount")
        )
        self.assertLess(
            main_order.index("rent_amount"), main_order.index("signature_date")
        )
        self.assertRegex(
            main_order,
            r"(?m)^set_progress\(100\)\n\w+_download$",
        )
        self.assertNotIn("###################### Main order", yaml_text)

    def test_separate_order_opt_in_preserves_reusable_form_flow(self):
        from .editor_utils import parse_interview_yaml

        _result, source = self._generate(
            ["users1_name_first", "rent_amount"], separate_main_order=True
        )
        model = parse_interview_yaml(source)
        orders = [
            b["data"] for b in model["blocks"] if b["index"] in model["order_blocks"]
        ]
        self.assertEqual(len(orders), 2)
        form, main = orders
        self.assertNotIn("mandatory", form)
        self.assertTrue(main["mandatory"])
        self.assertIn(form["id"] + " = True", form["code"])
        self.assertIn(form["id"], main["code"].splitlines())
        self.assertIn("rent_amount", form["code"])
        self.assertNotIn("rent_amount", main["code"])

    def test_survey_single_order_saves_answers_before_thank_you(self):
        from .editor_utils import parse_interview_yaml

        _result, source = self._generate(["rent_amount"], include_download_screen=False)
        self.assertIn("review and submit your answers", source)
        self.assertIn("A copy of your answers will be saved.", source)
        self.assertNotIn("download your completed form", source)
        model = parse_interview_yaml(source)
        orders = [
            b["data"] for b in model["blocks"] if b["index"] in model["order_blocks"]
        ]
        self.assertEqual(len(orders), 1)
        code = orders[0]["code"]
        self.assertLess(code.index("rent_amount"), code.index("saved_report_data"))
        self.assertLess(code.index("saved_report_data"), code.index("_thank_you"))


class TestAutoDraftPersonDetection(_TestAutoDraftBase):
    """Automatic drafts use the same person heuristics as the interactive flow."""

    @staticmethod
    def _people(yaml_text):
        return set(re.findall(r"(?m)^  - (\w+): ALPeopleList", yaml_text))

    def test_a_real_person_still_becomes_an_object(self):
        _result, yaml_text = self._generate(
            ["users1_name_first", "patient1_name_first", "patient1_phone_number"]
        )
        self.assertIn("patient", self._people(yaml_text))

    def test_things_that_are_not_people_do_not(self):
        _result, yaml_text = self._generate(
            [
                "users1_name_first",
                "case_name",
                "hearing_by_phone",
                "users1_notary_signature",
                "is_attorney_submission_method_email",
                "real_properties1_address_on_one_line",
            ]
        )
        people = self._people(yaml_text)
        for name in (
            "case",
            "hearing_by",
            "users1_notary",
            "is_attorney_submission_method",
            "real_properties",
        ):
            with self.subTest(name=name):
                self.assertNotIn(name, people)

    def test_a_custom_person_object_is_configured_not_just_declared(self):
        """A bare `patient: ALPeopleList` makes the interview ask from scratch."""
        _result, yaml_text = self._generate(
            [
                "users1_name_first",
                "patient1_name_first",
                "patient1_phone_number",
                "patient2_name_first",
            ]
        )
        self.assertIn(
            "  - patient: ALPeopleList.using(there_are_any=True)",
            yaml_text,
            "the form has room for two patients, so the list should say so",
        )
        _result, yaml_text = self._generate(
            ["users1_name_first", "patient1_name_first", "patient1_phone_number"]
        )
        self.assertIn(
            "  - patient: ALPeopleList.using(ask_number=True,target_number=1)",
            yaml_text,
        )

    def test_a_recognised_person_is_gathered_and_filled_in(self):
        _result, yaml_text = self._generate(
            ["users1_name_first", "patient1_name_first", "patient1_phone_number"]
        )
        self.assertIn("  patient.gather()", yaml_text)
        self.assertIn('- "patient1_name_first": ${ patient[0].name.first }', yaml_text)
        self.assertIn("table: patient.table", yaml_text)

    def test_every_object_referenced_is_declared(self):
        """The guess has to leave a runnable interview behind."""
        _result, yaml_text = self._generate(
            ["users1_name_first", "patient1_name_first", "patient1_phone_number"]
        )
        declared = set(re.findall(r"(?m)^  - (\w+):", yaml_text))
        order = yaml_text.split("id: interview_order_", 1)[1].split("\n---\n", 1)[0]
        referenced = set(
            re.findall(r"(?m)^  (\w+)(?:\.gather\(\)|\[\d+\]|\.\w)", order)
        )
        # AssemblyLine supplies these itself
        al_provided = {"users", "courts", "nav"}
        self.assertEqual(referenced - declared - al_provided, set())


class TestAutoDraftFieldNameNormalization(_TestAutoDraftBase):
    AWKWARD = ["Name", "Signature", "City State Zip", "users1_name_first"]

    @staticmethod
    def _attachment_fields(yaml_text):
        return re.findall(r'(?m)^      - "([^"]+)"', yaml_text)

    def test_off_by_default_but_reported(self):
        result, yaml_text = self._generate(self.AWKWARD)
        self.assertFalse(result.renames_applied)
        self.assertIn("Name", self._attachment_fields(yaml_text))
        self.assertEqual(
            dict(result.suggested_renames)["Name"],
            "users_name",
            "a caller needs to be able to offer the rename it didn't apply",
        )

    def test_applied_when_asked_for(self):
        result, yaml_text = self._generate(self.AWKWARD, normalize_field_names=True)
        self.assertTrue(result.renames_applied)
        attachment_fields = self._attachment_fields(yaml_text)
        self.assertIn("users_name", attachment_fields)
        self.assertIn("city_state_zip", attachment_fields)
        self.assertNotIn("Name", attachment_fields)
        # Already a good name, so left exactly as it was
        self.assertIn("users1_name_first", attachment_fields)

    def test_nothing_to_do_is_not_reported_as_something(self):
        result, _yaml_text = self._generate(
            ["users1_name_first", "docket_number"], normalize_field_names=True
        )
        self.assertEqual(result.suggested_renames, [])
        self.assertFalse(result.renames_applied)

    def test_the_callers_own_file_is_never_rewritten(self):
        """`generate_interview_from_path` is given someone else's PDF."""
        import hashlib
        import pikepdf

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = os.path.join(tmpdir, "caller_owned.pdf")
            pdf = pikepdf.Pdf.new()
            page = pdf.add_blank_page(page_size=(612, 792))
            field = pdf.make_indirect(
                pikepdf.Dictionary(
                    FT=pikepdf.Name("/Tx"),
                    T=pikepdf.String("Name"),
                    Ff=0,
                    Type=pikepdf.Name("/Annot"),
                    Subtype=pikepdf.Name("/Widget"),
                    Rect=pikepdf.Array([50, 700, 300, 716]),
                    F=4,
                    DA=pikepdf.String("/Helv 0 Tf 0 g"),
                )
            )
            page.Annots = pikepdf.Array([field])
            pdf.Root.AcroForm = pdf.make_indirect(
                pikepdf.Dictionary(
                    Fields=pikepdf.Array([field]),
                    DA=pikepdf.String("/Helv 0 Tf 0 g"),
                    NeedAppearances=True,
                )
            )
            pdf.save(pdf_path)
            before = hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest()

            output_dir = os.path.join(tmpdir, "out")
            os.makedirs(output_dir)
            result = generate_interview_from_path(
                pdf_path,
                output_dir=output_dir,
                create_package_zip=False,
                include_next_steps=False,
                normalize_field_names=True,
            )
            self.assertTrue(result.renames_applied)
            after = hashlib.sha256(Path(pdf_path).read_bytes()).hexdigest()
            self.assertEqual(before, after)


class TestRestApiFieldNameNormalization(unittest.TestCase):
    """The REST API and the editor both go through `generate_interview_from_bytes`."""

    def _generate(self, field_names, **options):
        from .api_utils import generate_interview_from_bytes

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "api.pdf"), field_names
            )
            return generate_interview_from_bytes(
                filename="api.pdf",
                content_bytes=Path(pdf_path).read_bytes(),
                mimetype="application/pdf",
                generation_options={
                    "create_package_zip": False,
                    "include_next_steps": False,
                    **options,
                },
            )

    def test_renames_are_reported_and_can_be_asked_for(self):
        payload = self._generate(["Name", "users1_name_first"])
        self.assertFalse(payload["field_renames_applied"])
        self.assertEqual(
            payload["suggested_field_renames"],
            [{"from": "Name", "to": "users_name"}],
        )

        applied = self._generate(
            ["Name", "users1_name_first"], normalize_field_names=True
        )
        self.assertTrue(applied["field_renames_applied"])
        self.assertIn('- "users_name"', applied["yaml_text"])

    def test_cross_template_type_warning_is_in_generation_payload(self):
        from .api_utils import generate_interview_from_bytes

        with tempfile.TemporaryDirectory() as tmpdir:
            text_path = _build_pdf_with_typed_field(
                os.path.join(tmpdir, "api_text.pdf"), "shared_answer", "/Tx"
            )
            checkbox_path = _build_pdf_with_typed_field(
                os.path.join(tmpdir, "api_checkbox.pdf"),
                "shared_answer",
                "/Btn",
            )
            payload = generate_interview_from_bytes(
                filename="api_text.pdf",
                content_bytes=Path(text_path).read_bytes(),
                mimetype="application/pdf",
                additional_documents=[
                    {
                        "filename": "api_checkbox.pdf",
                        "content_bytes": Path(checkbox_path).read_bytes(),
                        "mimetype": "application/pdf",
                    }
                ],
                generation_options={
                    "create_package_zip": False,
                    "include_next_steps": False,
                },
            )

        self.assertEqual(len(payload["warnings"]), 1)
        self.assertIn("shared_answer", payload["warnings"][0])
        self.assertIn("api_checkbox.pdf (yesno)", payload["warnings"][0])

    def test_the_option_survives_the_api_option_parsing(self):
        from .api_utils import coerce_generation_options

        self.assertEqual(
            coerce_generation_options({"normalize_field_names": "true"}),
            {"normalize_field_names": True},
        )

    def test_person_detection_matches_the_module(self):
        payload = self._generate(
            [
                "users1_name_first",
                "patient1_name_first",
                "patient1_phone_number",
                "case_name",
                "hearing_by_phone",
            ]
        )
        people = set(re.findall(r"(?m)^  - (\w+): ALPeopleList", payload["yaml_text"]))
        self.assertIn("patient", people)
        self.assertNotIn("case", people)
        self.assertNotIn("hearing_by", people)


class TestPersonObjectParity(unittest.TestCase):
    """The two ways an objects block gets built should agree.

    The interactive flow hands `generate_interview_artifacts` a list it built
    from the author's answers; the automatic paths let the Weaver guess with
    `_guess_objects_list`. Both go through `_normalize_objects`, so a person
    the author confirmed without saying how many should end up configured the
    same way as one the Weaver recognised on its own.
    """

    @staticmethod
    def _interview(field_names):
        from .interview_generator import DAFieldGroup, DAInterview, is_reserved_label

        interview = DAInterview()
        for field_name in field_names:
            field = interview.all_fields.appendObject()
            field.source_document_type = "pdf"
            field.group = (
                DAFieldGroup.BUILT_IN
                if is_reserved_label(field_name)
                else DAFieldGroup.CUSTOM
            )
            field.fill_in_pdf_attributes(
                (field_name, "", 0, [0, 0, 100, 20], "/Tx"), {}
            )
        interview.all_fields.gathered = True
        interview.all_fields.auto_label_fields()
        interview.all_fields.auto_mark_people_as_builtins()
        return interview

    def test_a_confirmed_person_is_configured_like_a_guessed_one(self):
        from .interview_generator import _normalize_objects, _PersonObjectSpec

        interview = self._interview(
            [
                "users1_name_first",
                "patient1_name_first",
                "patient1_phone_number",
                "patient2_name_first",
            ]
        )
        # What the interactive flow passes when the author skipped the count
        confirmed = _normalize_objects(
            [
                _PersonObjectSpec(name="users", params={}),
                _PersonObjectSpec(name="patient", params={}),
            ],
            interview=interview,
        )
        guessed = interview._guess_objects_list()
        self.assertEqual(
            {spec.name: spec.params for spec in confirmed},
            {spec.name: spec.params for spec in guessed},
        )
        self.assertEqual(
            {spec.name: spec.params for spec in guessed},
            {
                "users": {"ask_number": True, "target_number": 1},
                "patient": {"there_are_any": True},
            },
        )


class TestMultipleTemplates(unittest.TestCase):
    """A filing is often a petition plus an affidavit plus a cover sheet."""

    def _draft(self, templates, **options):
        """Draft one interview from several `(filename, field names)` pairs."""
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        paths = [
            _build_pdf_with_fields(os.path.join(tmpdir, name), field_names)
            for name, field_names in templates
        ]
        output_dir = os.path.join(tmpdir, "out")
        os.makedirs(output_dir)
        result = generate_interview_from_path(
            paths[0],
            output_dir=output_dir,
            create_package_zip=False,
            include_next_steps=False,
            additional_templates=paths[1:],
            **options,
        )
        return result, Path(result.yaml_path).read_text(encoding="utf-8")

    def test_repeated_packages_ignore_mtimes_and_keep_document_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            first = _build_pdf_with_fields(
                os.path.join(tmpdir, "zebra.pdf"),
                ["agent_child1_name_first", "agent1_name_first"],
            )
            second = _build_pdf_with_fields(
                os.path.join(tmpdir, "apple.pdf"), ["apple_note"]
            )

            def generate(timestamp):
                os.utime(first, (timestamp, timestamp))
                result = generate_interview_from_path(
                    first,
                    output_dir=tmpdir,
                    additional_templates=[second],
                    categories="['ZZ', 'AA', 'ZZ']",
                    include_next_steps=False,
                )
                with zipfile.ZipFile(result.package_zip_path) as package:
                    names = package.namelist()
                    self.assertEqual(
                        [Path(name).name for name in names if name.endswith(".pdf")],
                        ["zebra.pdf", "apple.pdf"],
                    )
                    yaml_name = next(name for name in names if name.endswith(".yml"))
                    self.assertEqual(
                        package.read(yaml_name), Path(result.yaml_path).read_bytes()
                    )
                    self.assertIn('tags:\n    - "AA"\n    - "ZZ"\n', result.yaml_text)
                    self.assertIn("elements=[zebra, apple]", result.yaml_text)
                    self.assertIn("agent_child[0].name.first", result.yaml_text)
                    self.assertTrue(
                        all(
                            entry.date_time == (1980, 1, 1, 0, 0, 0)
                            for entry in package.infolist()
                        )
                    )
                return Path(result.package_zip_path).read_bytes()

            self.assertEqual(generate(0), generate(1700000000))

    def test_every_template_contributes_fields_and_an_attachment(self):
        _result, yaml_text = self._draft(
            [
                ("petition.pdf", ["users1_name_first", "rent_amount"]),
                ("affidavit.pdf", ["users1_name_first", "landlord_visits"]),
            ]
        )

        self.assertIn("pdf template file: petition.pdf", yaml_text)
        self.assertIn("pdf template file: affidavit.pdf", yaml_text)
        # A field only the second template has still gets asked about.
        self.assertIn("landlord_visits", yaml_text)
        # Both documents are declared and both are in the bundle.
        self.assertIn("- petition: ALDocument.using(", yaml_text)
        self.assertIn("- affidavit: ALDocument.using(", yaml_text)
        self.assertRegex(
            yaml_text,
            r"al_user_bundle: ALDocumentBundle\.using\(elements=\[petition, affidavit\]",
        )
        self.assertIn("title=str(petition_title)", yaml_text)
        self.assertIn("template: petition_title", yaml_text)
        self.assertIn("title=str(affidavit_title)", yaml_text)
        self.assertIn("template: affidavit_title", yaml_text)
        self.assertIn("title=str(al_user_bundle_title)", yaml_text)
        self.assertIn("template: al_user_bundle_title", yaml_text)
        self.assertNotIn("template: petition.title", yaml_text)

    def test_bundle_order_follows_the_order_the_templates_were_given(self):
        _result, yaml_text = self._draft(
            [
                ("cover_sheet.pdf", ["docket_number"]),
                ("petition.pdf", ["users1_name_first"]),
                ("affidavit.pdf", ["rent_amount"]),
            ]
        )
        self.assertRegex(
            yaml_text,
            r"elements=\[cover_sheet, petition, affidavit\]",
        )

    def test_the_interview_is_named_after_the_first_template(self):
        result, yaml_text = self._draft(
            [
                ("petition_to_enforce.pdf", ["users1_name_first"]),
                ("affidavit_of_indigency.pdf", ["rent_amount"]),
            ]
        )
        self.assertTrue(
            os.path.basename(str(result.yaml_path)).startswith("petition_to_enforce")
        )
        self.assertIn("Petition to enforce", yaml_text)

    def test_field_renaming_reaches_every_pdf(self):
        result, yaml_text = self._draft(
            [
                ("petition.pdf", ["Name", "users1_name_first"]),
                ("affidavit.pdf", ["City State Zip"]),
            ],
            normalize_field_names=True,
        )

        self.assertTrue(result.renames_applied)
        self.assertEqual(
            result.suggested_renames_by_template,
            {
                "petition.pdf": [("Name", "users_name")],
                "affidavit.pdf": [("City State Zip", "city_state_zip")],
            },
        )
        # And the rewritten copies are reported, because the YAML now names
        # fields that only exist in them.
        self.assertEqual(
            sorted(result.normalized_template_paths),
            ["affidavit.pdf", "petition.pdf"],
        )
        for normalized_path in result.normalized_template_paths.values():
            self.assertTrue(os.path.exists(normalized_path))
        self.assertIn('- "users_name"', yaml_text)
        self.assertIn('- "city_state_zip"', yaml_text)
        self.assertNotIn('- "City State Zip"', yaml_text)

    def test_templates_sharing_a_filename_do_not_collide(self):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        first_dir = os.path.join(tmpdir, "first")
        second_dir = os.path.join(tmpdir, "second")
        os.makedirs(first_dir)
        os.makedirs(second_dir)
        first = _build_pdf_with_fields(
            os.path.join(first_dir, "form.pdf"), ["users1_name_first"]
        )
        second = _build_pdf_with_fields(
            os.path.join(second_dir, "form.pdf"), ["rent_amount"]
        )
        output_dir = os.path.join(tmpdir, "out")
        os.makedirs(output_dir)
        result = generate_interview_from_path(
            first,
            output_dir=output_dir,
            create_package_zip=False,
            include_next_steps=False,
            additional_templates=[second],
        )
        yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn("pdf template file: form.pdf", yaml_text)
        self.assertIn("pdf template file: form_2.pdf", yaml_text)

    def test_templates_whose_names_differ_only_by_extension_do_not_collide(self):
        """`output.mako` names each document after the file without its suffix."""
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        pdf = _build_pdf_with_fields(
            os.path.join(tmpdir, "petition.pdf"), ["users1_name_first"]
        )
        docx = os.path.join(tmpdir, "petition.docx")
        shutil.copyfile(
            Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx", docx
        )
        output_dir = os.path.join(tmpdir, "out")
        os.makedirs(output_dir)
        result = generate_interview_from_path(
            pdf,
            output_dir=output_dir,
            create_package_zip=False,
            include_next_steps=False,
            additional_templates=[docx],
        )
        # Both files keep the name they arrived with.
        self.assertEqual(result.template_names, ["petition.pdf", "petition.docx"])
        yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        # The extension is what tells the two documents apart, so it is what
        # ends up in the names -- not a number.
        self.assertIn(
            '- petition_pdf: ALDocument.using(filename="petition_pdf"', yaml_text
        )
        self.assertIn(
            '- petition_docx: ALDocument.using(filename="petition_docx"', yaml_text
        )
        self.assertRegex(yaml_text, r"elements=\[petition_pdf, petition_docx\]")
        self.assertIn("pdf template file: petition.pdf", yaml_text)
        self.assertIn("docx template file: petition.docx", yaml_text)

    def test_a_missing_companion_template_is_reported(self):
        tmpdir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmpdir, True)
        first = _build_pdf_with_fields(
            os.path.join(tmpdir, "form.pdf"), ["users1_name_first"]
        )
        with self.assertRaises(FileNotFoundError):
            generate_interview_from_path(
                first,
                output_dir=tmpdir,
                create_package_zip=False,
                additional_templates=[os.path.join(tmpdir, "nope.pdf")],
            )


class TestUploadedTemplateNaming(unittest.TestCase):
    """A template's name has to be one Docassemble can resolve.

    https://github.com/SuffolkLITLab/docassemble-ALWeaver/issues/1059
    """

    def _interview_with(self, templates):
        from docassemble.base.util import DAFileList
        from .interview_generator import DAInterview

        interview = DAInterview()
        interview.uploaded_templates = DAFileList(
            "uploaded_templates", auto_gather=False, gathered=True
        )
        for index, template in enumerate(templates):
            interview.uploaded_templates[index] = template
        interview._rename_uploaded_templates_safely()
        return [document.filename for document in interview.uploaded_templates]

    def test_an_uploaded_file_loses_its_punctuation(self):
        from docassemble.base.util import DAFile

        names = self._interview_with(
            [DAFile("one", filename="93A demand letter (1).docx")]
        )
        self.assertEqual(names, ["93A_demand_letter_1.docx"])

    def test_two_names_that_become_the_same_are_kept_apart(self):
        from docassemble.base.util import DAFile

        names = self._interview_with(
            [
                DAFile("one", filename="demand (1).docx"),
                DAFile("two", filename="demand 1.docx"),
            ]
        )
        self.assertEqual(names, ["demand_1.docx", "demand_1_2.docx"])

    def test_a_static_file_keeps_the_name_that_finds_it_on_disk(self):
        from .interview_generator import _make_static_file_from_path

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "already_safe.docx")
            shutil.copyfile(
                Path(__file__).parent / "test/test_docx_no_pdf_field_names.docx", path
            )
            # `_resolve_template_inputs` has already named these, and the name
            # is how the file is found again.
            static_file = _make_static_file_from_path(
                path, filename="petition (1).docx"
            )
            self.assertEqual(self._interview_with([static_file]), ["petition (1).docx"])


class TestZeroBasedGeneration(unittest.TestCase):
    def test_zero_based_people_generate_with_a_warning(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "zero_based.pdf"),
                ["users0_name_first", "users1_name_first", "users[0]_phone"],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn('"users0_name_first": ${ users[0].name.first }', yaml_text)
        self.assertIn('"users1_name_first": ${ users.item(1).name.first }', yaml_text)
        self.assertIn('"users[0]_phone": ${ users[0].phone_number }', yaml_text)
        self.assertTrue(
            any("numbers users from 0" in warning for warning in result.warnings),
            result.warnings,
        )


class TestRoleQuestion(unittest.TestCase):
    def _order_for(self, **overrides):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "role_form.pdf"), ["users1_name_first"]
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                interview_overrides={"typical_role": "unknown", **overrides},
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        return yaml_text.split("id: interview_order_", 1)[1].split("\n---", 1)[0]

    def test_a_court_case_asks_which_side_the_user_is_on(self):
        self.assertIn("\n  user_ask_role\n", self._order_for(form_type="existing_case"))

    def test_forms_outside_a_court_case_do_not(self):
        for form_type in ["letter", "other_form", "other"]:
            with self.subTest(form_type=form_type):
                self.assertNotIn("user_ask_role", self._order_for(form_type=form_type))


class TestDefaultPublishingMetadata(unittest.TestCase):
    def test_metadata_has_a_drafted_can_i_use_this_form_without_ai(self):
        """Every no-AI draft used to fail the CourtFormsOnline metadata check."""
        from dayamlchecker.yaml_structure import find_errors_from_string

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "motion_to_reconsider.pdf"),
                ["users1_name_first", "reason_for_request"],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                interview_overrides={"form_type": "existing_case"},
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn(
            "  can_I_use_this_form: |\n    Use this interview if you need to file the",
            yaml_text,
        )
        intro = yaml_text.split(" intro\n", 1)[1].split("\n---", 1)[0]
        self.assertNotIn("Use this interview if you need to", intro)
        errors = [
            str(getattr(error, "err_str", "") or error)
            for error in find_errors_from_string(yaml_text, input_file="draft.yml")
        ]
        self.assertFalse(errors, "\n".join(errors))


class TestListSlotsInAttachments(unittest.TestCase):
    def test_slots_past_what_the_user_entered_read_as_blank(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "family_form.pdf"),
                [
                    "users1_name_first",
                    "users2_name_first",
                    "children1_name_first",
                    "children2_name_first",
                ],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        attachment = yaml_text.split("pdf template file:", 1)[1]
        # Both lists are declared with `there_are_any=True`, so their first
        # slot is always filled and read directly
        self.assertIn("- children: ALPeopleList.using(there_are_any=True)", yaml_text)
        self.assertIn('"users1_name_first": ${ users[0].name.first }', attachment)
        self.assertIn('"children1_name_first": ${ children[0].name.first }', attachment)
        # Later slots may be past the people the user entered
        self.assertIn('"users2_name_first": ${ users.item(1).name.first }', attachment)
        self.assertIn(
            '"children2_name_first": ${ children.item(1).name.first }', attachment
        )

    def test_a_list_that_always_has_someone_is_left_plain(self):
        from .interview_generator import _PersonObjectSpec

        lists = ig_lists(
            [
                _PersonObjectSpec("users", params={"there_are_any": True}),
                _PersonObjectSpec("children", params={"ask_number": True}),
                _PersonObjectSpec(
                    "decedents", params={"ask_number": True, "target_number": 1}
                ),
                _PersonObjectSpec("fees", type="DADict"),
            ]
        )
        self.assertEqual(lists, {"users": True, "children": False, "decedents": True})


def ig_lists(objects):
    from .interview_generator import lists_that_may_run_short

    return lists_that_may_run_short(objects)


class TestNoAIGroupingMakesNoModelCalls(unittest.TestCase):
    def test_generation_without_ai_never_asks_formfyxer_to_group(self):
        """It used to send field names to gpt-5-nano whenever a key was set."""
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "grouping.pdf"),
                ["notice_type_mail", "notice_type_email", "vehicle_year"],
            )
            with patch.object(
                interview_generator_module.formfyxer,
                "cluster_screens",
                side_effect=AssertionError("no-AI generation called a model"),
            ):
                result = generate_interview_from_path(
                    pdf_path,
                    output_dir=tmpdir,
                    create_package_zip=False,
                    include_next_steps=False,
                )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn("question: |\n  Notice type\n", yaml_text)


class TestChoicesFromDocxLogic(unittest.TestCase):
    def test_the_templates_own_tests_become_the_choices(self):
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "appeal_entry.docx")
            document = docx.Document()
            for line in [
                "{%p if filing_fee_option == 'pay' %}Paid{%p endif %}",
                "{%p if filing_fee_option == ‘waiver’ %}Waived{%p endif %}",
                "{%p if filer_role == 'attorney' %}Counsel{%p endif %}",
                "{%p for key in evaluations %}{%p if evaluations[key] %}"
                "{{ key }}{%p endif %}{%p endfor %}",
                "{%p if evaluations['Speech therapy'] %}S{%p endif %}",
            ]:
                document.add_paragraph(line)
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn(
            ": filing_fee_option\n    input type: radio\n    choices:\n"
            '      - "Pay": "pay"\n      - "Waiver": "waiver"\n',
            yaml_text,
        )
        self.assertIn(
            ": filer_role\n    input type: radio\n    choices:\n"
            '      - "Yes": "attorney"\n      - "No": "not_attorney"\n',
            yaml_text,
        )
        self.assertIn(
            ": evaluations\n    datatype: checkboxes\n    choices:\n"
            '      - "Speech therapy": "Speech therapy"\n',
            yaml_text,
        )
        # The ticked box is one key of the answer, not a question of its own
        self.assertNotIn(": evaluations['Speech therapy']", yaml_text)
        self.assertNotIn("evaluations: DADict", yaml_text)
        TestGenerateInterviewFromPath._run_dayamlchecker_text(self, yaml_text)


class TestCheckboxSets(unittest.TestCase):
    def _generate(self, field_names):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "release_request.pdf"), field_names
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            return Path(result.yaml_path).read_text(encoding="utf-8"), result

    def test_boxes_sharing_a_name_become_one_checkboxes_question(self):
        yaml_text, result = self._generate(
            [
                ("proceeding_is_adoption", "/Btn"),
                ("proceeding_is_name_change", "/Btn"),
                ("proceeding_is_other", "/Btn"),
                "type_of_proceeding_other",
            ]
        )
        self.assertIn(
            ": proceeding_is\n    datatype: checkboxes\n    choices:\n"
            "      - Adoption: adoption\n      - Name change: name_change\n"
            "      - Other: other\n",
            yaml_text,
        )
        attachment = yaml_text.split("pdf template file:", 1)[1]
        self.assertIn(
            "\"proceeding_is_name_change\": ${ proceeding_is['name_change'] }",
            attachment,
        )
        self.assertNotIn(": proceeding_is_adoption\n", yaml_text)
        self.assertTrue(
            any("change it to radio buttons" in note for note in result.warnings)
        )

    def test_boxes_that_only_share_a_filler_word_stay_separate(self):
        yaml_text, _result = self._generate(
            [("has_car", "/Btn"), ("has_bank_account", "/Btn")]
        )
        self.assertIn(": has_car\n    datatype: yesno", yaml_text)
        self.assertIn(": has_bank_account\n    datatype: yesno", yaml_text)


class TestCheckboxSetsLeaveParallelQuestionsAlone(unittest.TestCase):
    _generate = TestCheckboxSets._generate

    def test_boxes_named_by_a_pattern_stay_separate(self):
        yaml_text, _result = self._generate(
            [("fmv_yesno", "/Btn"), ("fmv_authorization_yesno", "/Btn")]
        )
        self.assertIn(": fmv_yesno\n    datatype: yesno", yaml_text)
        self.assertIn(": fmv_authorization_yesno\n    datatype: yesno", yaml_text)


class TestMoneyAfterAPrintedDollarSign(unittest.TestCase):
    def test_a_box_the_form_already_prints_a_dollar_sign_for_uses_thousands(self):
        import pikepdf

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "rent_form.pdf"),
                ["rent_amount", "fee_amount", "vehicle_pv"],
            )
            # Print "$" just left of the first box only, as many forms do
            pdf = pikepdf.Pdf.open(pdf_path, allow_overwriting_input=True)
            page = pdf.pages[0]
            page.Resources = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(
                    F1=pikepdf.Dictionary(
                        Type=pikepdf.Name("/Font"),
                        Subtype=pikepdf.Name("/Type1"),
                        BaseFont=pikepdf.Name("/Helvetica"),
                    )
                )
            )
            # Third box (y=686): a "$" says it's money though its name doesn't
            page.Contents = pdf.make_stream(
                b"BT /F1 10 Tf 40 733 Td ($) Tj ET BT /F1 10 Tf 40 689 Td ($) Tj ET"
            )
            pdf.save(pdf_path)

            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            attachment = (
                Path(result.yaml_path)
                .read_text(encoding="utf-8")
                .split("pdf template file:", 1)[1]
            )

        self.assertIn(
            '"rent_amount": ${ thousands(rent_amount, show_decimals=True) }',
            attachment,
        )
        self.assertIn('"fee_amount": ${ currency(fee_amount) }', attachment)
        self.assertIn(
            '"vehicle_pv": ${ thousands(vehicle_pv, show_decimals=True) }', attachment
        )


class TestMappedFieldsKeepTheirExpression(unittest.TestCase):
    def test_people_fields_print_their_assembly_line_attribute(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "people.pdf"),
                [
                    "children1_birthdate",
                    ("users1_signature", "/Sig"),
                    "users1_name_first",
                ],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            attachment = (
                Path(result.yaml_path)
                .read_text(encoding="utf-8")
                .split("pdf template file:", 1)[1]
            )
        self.assertIn(
            '"children1_birthdate": ${ children[0].birthdate.format() }', attachment
        )
        self.assertIn(
            '"users1_signature": ${ users[0].signature_if_final(i) }', attachment
        )


class TestTitlePrecedence(unittest.TestCase):
    def _generate(self, drafted_title, **options):
        from .interview_generator import DAInterview

        def fake_prefill(interview, apply=True):
            if drafted_title:
                interview.llm_draft_title = drafted_title
            return True

        def no_op(interview, *args, **kwargs):
            return False

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "upload_123.pdf"), ["reason_for_request"]
            )
            with (
                patch.object(DAInterview, "llm_prefill_metadata", fake_prefill),
                patch.object(DAInterview, "llm_predict_state", no_op),
                patch.object(DAInterview, "llm_refine_field_labels", no_op),
                patch.object(DAInterview, "llm_group_fields", no_op),
                patch.object(DAInterview, "_prefetch_reference_site", no_op),
            ):
                result = generate_interview_from_path(
                    pdf_path,
                    output_dir=tmpdir,
                    create_package_zip=False,
                    include_next_steps=False,
                    use_llm_assist=True,
                    exact_name="Motion_to_Reconsider_fielded.pdf",
                    **options,
                )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            return yaml_text.split("metadata:\n  title: >-\n    ", 1)[1].split("\n")[0]

    def test_an_ai_drafted_title_beats_the_upload_name(self):
        self.assertEqual(
            self._generate("Motion to Reconsider a Court Decision"),
            "Motion to Reconsider a Court Decision",
        )

    def test_the_cleaned_upload_name_is_the_fallback(self):
        self.assertEqual(self._generate(""), "Motion to reconsider")

    def test_a_title_the_author_typed_beats_both(self):
        self.assertEqual(
            self._generate("AI title", title="My own title"), "My own title"
        )
        self.assertEqual(
            self._generate(
                "AI title", interview_overrides={"title": "From the editor"}
            ),
            "From the editor",
        )


class TestOtherDetailsShowOnlyWhenOtherIsChosen(unittest.TestCase):
    def test_other_details_follow_their_choice(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "release_request.pdf"),
                [
                    ("proceeding_is_adoption", "/Btn"),
                    ("proceeding_is_name_change", "/Btn"),
                    ("proceeding_is_other", "/Btn"),
                    "case_name",
                    "docket_number_text",
                    "type_of_proceeding_other",
                    ("has_other_income", "/Btn"),
                    "other_income_explain",
                ],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        # On the same screen as its choice, right after it, shown only for it
        self.assertRegex(
            yaml_text,
            r": proceeding_is\n    datatype: checkboxes\n(?:    .*\n)*"
            r"  - \".*\": type_of_proceeding_other\n(?:    .*\n)*?"
            r"    show if: proceeding_is\['other'\]\n",
        )
        self.assertIn("    show if: has_other_income\n", yaml_text)
        attachment = yaml_text.split("pdf template file:", 1)[1]
        self.assertIn(
            '"type_of_proceeding_other": ${ type_of_proceeding_other if '
            "proceeding_is['other'] else \"\" }",
            attachment,
        )
        self.assertIn(
            '"other_income_explain": ${ other_income_explain if has_other_income '
            'else "" }',
            attachment,
        )
        # Only the two "other" details are conditional
        self.assertEqual(len(re.findall(r"(?m)^    show if: \S", yaml_text)), 2)
        TestGenerateInterviewFromPath._run_dayamlchecker_text(self, yaml_text)


class TestNumberedRowsBecomeLists(unittest.TestCase):
    def test_vehicle_rows_are_gathered_as_an_al_vehicle_list(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "assets.pdf"),
                [
                    f"vehicle_{attribute}_{row}"
                    for row in (1, 2)
                    for attribute in ("year_make_model", "pv", "purpose")
                ],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn("  - docassemble.ALToolbox:al_income.yml\n", yaml_text)
        self.assertIn(
            "  - vehicles: ALVehicleList.using(ask_number=True,"
            "complete_attribute='complete')",
            yaml_text,
        )
        order = yaml_text.split("id: interview_order_", 1)[1].split("\n---", 1)[0]
        self.assertIn("  vehicles.gather()\n", order)
        self.assertNotIn("vehicle_pv_1", order)
        self.assertIn('  - "Purpose": vehicles[i].purpose\n', yaml_text)
        attachment = yaml_text.split("pdf template file:", 1)[1]
        self.assertIn(
            '"vehicle_year_make_model_1": ${ vehicles.item(0).year_make_model() }',
            attachment,
        )
        self.assertIn(
            '"vehicle_pv_2": ${ currency(vehicles[1].market_value) '
            'if vehicles.number() > 1 else "" }',
            attachment,
        )
        # A third vehicle goes to the addendum
        self.assertIn('.overflow_fields["vehicles"].overflow_trigger = 2', yaml_text)
        self.assertIn("has_addendum=True", yaml_text)
        TestGenerateInterviewFromPath._run_dayamlchecker_text(self, yaml_text)


class _StructureOnlyLlms:
    """Answers the structure prompt; every other AI step gets nothing back."""

    def chat_completion(self, **kwargs):
        if "Propose only changes the form's own text supports" not in str(
            kwargs.get("system_message", "")
        ):
            return {}
        return {
            "remaps": [
                {
                    "field": "date_of_birth",
                    "label": "user_birthdate",
                    "evidence": "Date of Birth",
                },
                {
                    "field": "case_name",
                    "label": "user_birthdate",
                    "evidence": "not in the form",
                },
            ],
            "choice_groups": [
                {"field": "proceeding_is", "kind": "radio", "evidence": "check one"}
            ],
            "conditions": [],
        }

    def classify_text(self, **kwargs):
        return "other"


class TestAIStructureProposals(unittest.TestCase):
    def test_checked_proposals_reshape_the_draft_and_are_reported(self):
        from .interview_generator import DAInterview

        context = "Type of proceeding (check one): Adoption Other. Date of Birth"
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "cari.pdf"),
                [
                    ("proceeding_is_adoption", "/Btn"),
                    ("proceeding_is_other", "/Btn"),
                    "date_of_birth",
                    "case_name",
                ],
            )
            with (
                patch.object(
                    interview_generator_module,
                    "_load_llms_module",
                    return_value=_StructureOnlyLlms(),
                ),
                patch.object(
                    DAInterview, "_llm_context_text", lambda self, **kwargs: context
                ),
            ):
                result = generate_interview_from_path(
                    pdf_path,
                    output_dir=tmpdir,
                    create_package_zip=False,
                    include_next_steps=False,
                    use_llm_assist=True,
                )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        attachment = yaml_text.split("pdf template file:", 1)[1]
        self.assertIn('"date_of_birth": ${ users[0].birthdate.format() }', attachment)
        self.assertIn(
            "\"proceeding_is_other\": ${ proceeding_is == 'other' }", attachment
        )
        self.assertIn(": proceeding_is\n    input type: radio\n", yaml_text)
        # The remap with no support in the form text was not applied
        self.assertIn('"case_name": ${ case_name }', attachment)
        notes = "\n".join(result.warnings)
        self.assertIn("date_of_birth is now users[0].birthdate.format()", notes)
        self.assertIn("“Date of Birth”", notes)
        self.assertIn("only one of proceeding_is may be chosen", notes)
        self.assertNotIn("change it to radio buttons", notes)

    def test_the_structure_question_goes_out_before_metadata_drafting(self):
        """The slower structure model runs while the metadata is drafted."""
        from .interview_generator import DAInterview

        order = []
        ask = DAInterview.ask_for_structure

        def recording_ask(interview):
            order.append("structure")
            return ask(interview)

        def recording_prefill(interview, apply=True):
            order.append("metadata")
            return False

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "form.pdf"), ["date_of_birth"]
            )
            with (
                patch.object(
                    interview_generator_module,
                    "_load_llms_module",
                    return_value=_StructureOnlyLlms(),
                ),
                patch.object(
                    DAInterview,
                    "_llm_context_text",
                    lambda self, **kwargs: "Date of Birth",
                ),
                patch.object(DAInterview, "ask_for_structure", recording_ask),
                patch.object(DAInterview, "llm_prefill_metadata", recording_prefill),
            ):
                result = generate_interview_from_path(
                    pdf_path,
                    output_dir=tmpdir,
                    create_package_zip=False,
                    include_next_steps=False,
                    use_llm_assist=True,
                )
        self.assertEqual(order, ["structure", "metadata"])
        self.assertIn("date_of_birth is now", "\n".join(result.warnings))


class TestStateDependencies(unittest.TestCase):
    def test_a_massachusetts_draft_includes_al_massachusetts(self):
        """Without it, `trial_court.division` has no question and the interview fails."""
        from .interview_generator import DAInterview

        def predict_massachusetts(interview, apply=True):
            interview.state = "MA"
            return True

        def no_op(interview, *args, **kwargs):
            return False

        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "court_form.pdf"), ["court_division", "case_name"]
            )
            with (
                patch.object(DAInterview, "llm_predict_state", predict_massachusetts),
                patch.object(DAInterview, "llm_prefill_metadata", no_op),
                patch.object(DAInterview, "llm_propose_structure", no_op),
                patch.object(DAInterview, "llm_refine_field_labels", no_op),
                patch.object(DAInterview, "llm_group_fields", no_op),
                patch.object(DAInterview, "_prefetch_reference_site", no_op),
            ):
                result = generate_interview_from_path(
                    pdf_path,
                    output_dir=tmpdir,
                    create_package_zip=True,
                    include_next_steps=False,
                    use_llm_assist=True,
                )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            with zipfile.ZipFile(result.package_zip_path) as archive:
                package_files = "\n".join(
                    archive.read(name).decode("utf-8", "replace")
                    for name in archive.namelist()
                    if name.endswith(("setup.py", "pyproject.toml"))
                )

        self.assertIn(
            "  - docassemble.ALMassachusetts:al_massachusetts.yml\n", yaml_text
        )
        self.assertIn("docassemble.ALMassachusetts", package_files)
        # Massachusetts's default organization comes with its package dependency
        self.assertIn("  - docassemble.MassAccess:massaccess.yml\n", yaml_text)
        self.assertIn("docassemble.MassAccess", package_files)
        self.assertIn('"court_division": ${ trial_court.division }', yaml_text)

    def test_other_states_do_not_get_every_jurisdiction(self):
        from .interview_generator import DAInterview

        interview = DAInterview()
        interview.state = "ZZ"
        self.assertEqual(interview.dependency_choices(), [])


class TestCourtDetailsOutsideMassachusetts(unittest.TestCase):
    def test_court_attributes_get_a_question_without_al_massachusetts(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "court_form.pdf"),
                ["court_division", "court_county", "case_name"],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
                jurisdiction="VT",
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertNotIn("al_massachusetts.yml", yaml_text)
        self.assertIn('  - "Division": trial_court.division\n', yaml_text)
        self.assertIn('  - "County": trial_court.address.county\n', yaml_text)
        self.assertNotIn('"Department": trial_court.department', yaml_text)
        TestGenerateInterviewFromPath._run_dayamlchecker_text(self, yaml_text)


class TestReviewScreenWithDictionaryKeys(unittest.TestCase):
    def test_review_lines_quote_keys_safely(self):
        """`showifdef('x['Zip']')` broke the whole interview on a live server."""
        import ast
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "inspection_letter.docx")
            document = docx.Document()
            document.add_paragraph('{{ inspector_information["Zip"] }}')
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        review = yaml_text.split("\nreview:", 1)[1].split("\n---", 1)[0]
        expressions = re.findall(r"\$\{ (.+?) \}$", review, re.M)
        self.assertIn("showifdef(\"inspector_information['Zip']\")", expressions)
        for expression in expressions:
            ast.parse(expression, mode="eval")


class TestNamelessPdfFields(unittest.TestCase):
    def test_a_field_with_no_name_is_left_out_with_a_note(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "nameless.pdf"),
                [("", "/Sig"), ("rep_payee_signature", "/Sig"), "case_name"],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertNotRegex(yaml_text, r"(?m)^signature: *$")
        self.assertNotIn('- "": ', yaml_text)
        self.assertIn(
            '"rep_payee_signature": ${ rep_payee[0].signature_if_final(i) }', yaml_text
        )
        self.assertTrue(any("no usable name" in w for w in result.warnings))


class TestSingleDocxPerson(unittest.TestCase):
    def test_a_person_the_template_never_indexes_is_one_individual(self):
        """`requestor: ALPeopleList` made `requestor.address` unfindable."""
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "evaluation_request.docx")
            document = docx.Document()
            for line in [
                "{{ requestor.name.full() }}",
                "{{ requestor.address.block() }}",
                "{{ requestor.phone_number }}",
            ]:
                document.add_paragraph(line)
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")

        self.assertIn("  - requestor: ALIndividual\n", yaml_text)
        self.assertNotIn("requestor: ALPeopleList", yaml_text)
        self.assertNotIn("requestor[i]", yaml_text)
        TestGenerateInterviewFromPath._run_dayamlchecker_text(self, yaml_text)


class TestSignatureFieldsForMissingPeople(unittest.TestCase):
    def test_a_second_signer_is_only_listed_when_there_is_one(self):
        """`guardians[1].signature` with one guardian was an IndexError."""
        from .interview_generator import signature_fields_expression

        expression = signature_fields_expression(
            ["users[0].signature", "users[1].signature", "children[0].signature"],
            {"users": True, "children": False},
        )
        self.assertEqual(
            expression,
            "['users[0].signature'] + (['users[1].signature'] if users.number() > 1 "
            "else []) + (['children[0].signature'] if children.number() > 0 else [])",
        )

    def test_generated_interview_guards_later_signers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_path = _build_pdf_with_fields(
                os.path.join(tmpdir, "two_guardians.pdf"),
                [("users1_signature", "/Sig"), ("users2_signature", "/Sig")],
            )
            result = generate_interview_from_path(
                pdf_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn(
            "signature_fields = ['users[0].signature'] + (['users[1].signature'] "
            "if users.number() > 1 else [])",
            yaml_text,
        )


class TestIncludedDocxTemplates(unittest.TestCase):
    def test_an_included_subdocument_is_called_out(self):
        """SNAP's template included three files that weren't uploaded with it."""
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "snap_all.docx")
            document = docx.Document()
            document.add_paragraph("{{p include_docx_template(‘snap-summary.docx’) }}")
            document.add_paragraph("{{ client_name }}")
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
        self.assertTrue(
            any("includes snap-summary.docx" in note for note in result.warnings),
            result.warnings,
        )


class TestDocxUploadedFiles(unittest.TestCase):
    def test_looping_over_uploads_asks_for_the_files(self):
        """`exhibits[0].filename` as text failed on a live server."""
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "motion.docx")
            document = docx.Document()
            document.add_paragraph(
                "{%p for exhibit in exhibits %}{{ exhibit.filename }}{%p endfor %}"
            )
            document.add_paragraph("{{ reason_for_extension }}")
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn(": exhibits\n    datatype: file\n", yaml_text)
        self.assertNotIn("exhibits[0].filename", yaml_text)


class TestDocxExhibitDocuments(unittest.TestCase):
    def test_an_exhibit_document_is_declared_and_gathered(self):
        """`appendix.exhibits.there_are_any` crashed when `appendix` was an ALIndividual."""
        import docx
        from dayamlchecker.yaml_structure import find_errors_from_string

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "appellee_brief.docx")
            document = docx.Document()
            document.add_paragraph(
                "{%p if record_appendix_document.exhibits.there_are_any %}"
                "Record appendix attached{%p endif %}"
            )
            document.add_paragraph("{{ appeal_arguments }}")
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
        self.assertIn(
            "record_appendix_document: ALExhibitDocument.using(title='Record appendix'",
            yaml_text,
        )
        self.assertNotIn("record_appendix_document: ALIndividual", yaml_text)
        self.assertIn("  record_appendix_document.exhibits.gather()\n", yaml_text)
        # AssemblyLine's own exhibit questions ask, not a custom yes/no
        self.assertNotIn(": record_appendix_document.exhibits.there_are_any", yaml_text)
        self.assertNotIn("record_appendix_document.name.first", yaml_text)
        self.assertRegex(yaml_text, r"al_user_bundle: .*record_appendix_document\]")
        self.assertEqual(find_errors_from_string(yaml_text, input_file="x.yml"), [])


class TestDocxPronouns(unittest.TestCase):
    def test_printed_pronouns_use_assemblyline(self):
        """Printing the checkbox answer listed every pronoun choice."""
        import docx

        with tempfile.TemporaryDirectory() as tmpdir:
            docx_path = os.path.join(tmpdir, "brief.docx")
            document = docx.Document()
            document.add_paragraph("{{ users[0] }}")
            paragraph = document.add_paragraph("Your pronouns: {{ users[0]")
            # Word often splits an expression across runs
            paragraph.add_run(".pronouns }}")
            document.add_paragraph(
                "{% if users[0].pronouns['he/him/his'] %}x{% endif %}"
            )
            document.save(docx_path)
            result = generate_interview_from_path(
                docx_path,
                output_dir=tmpdir,
                create_package_zip=False,
                include_next_steps=False,
            )
            yaml_text = Path(result.yaml_path).read_text(encoding="utf-8")
            copy = result.normalized_template_paths["brief.docx"]
            with zipfile.ZipFile(copy) as packaged:
                xml = packaged.read("word/document.xml").decode("utf-8")
        self.assertIn("users[i].pronoun_fields(", yaml_text)
        self.assertNotIn('"Users[0].pronouns"', yaml_text)
        self.assertIn("list_pronouns()", xml)
        # A lookup of one choice still reads the checkbox answer
        self.assertIn("pronouns[&apos;he/him/his&apos;]", xml.replace("'", "&apos;"))
        self.assertTrue(any("list_pronouns()" in note for note in result.warnings))

    def test_rewrite_leaves_other_uses_alone(self):
        rewrite = interview_generator_module._list_printed_pronouns
        self.assertEqual(
            rewrite("{{ users[0].pronouns }} and {{ other_parties[1].pronouns }}"),
            "{{ users[0].list_pronouns() }} and {{ other_parties[1].list_pronouns() }}",
        )
        for unchanged in [
            "{{ users[0].pronouns['he/him/his'] }}",
            "{{ users[0].pronouns.true_values() }}",
            "{{ users[0].list_pronouns() }}",
            "Pronouns are words like he or she",
        ]:
            with self.subTest(text=unchanged):
                self.assertEqual(rewrite(unchanged), unchanged)
