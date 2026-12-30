# do not pre-load

from pathlib import Path

import yaml
from docassemble.base.util import DAList, DAObject


def test_wizard_objects_are_alphabetical_with_their_own_quantities():
    wizard = Path(__file__).parent / "data/questions/assembly_line.yml"
    (code,) = (
        block["code"]
        for block in yaml.safe_load_all(wizard.read_text(encoding="utf-8"))
        if isinstance(block, dict)
        and "code" in block
        and isinstance(block.get("need"), list)
        and {"people_quantities", "person_candidates"}.issubset(block["need"])
    )

    # The test must catch a missing sort even on a lucky hash seed.
    class ReverseSet(set):
        def __iter__(self):
            return iter(sorted(super().__iter__(), reverse=True))

    context = {
        "DAList": DAList,
        "DAObject": DAObject,
        "person_candidates": ReverseSet(
            ["witnesses", "users", "agents", "other_parties"]
        ),
        "people_quantities": {"agents": "more", "users": "one"},
    }
    exec(code, context)
    assert context["objects"].gathered
    assert all(obj.type == "ALPeopleList" for obj in context["objects"])
    assert [(obj.name, obj.params) for obj in context["objects"]] == [
        ("agents", {"there_are_any": True}),
        ("other_parties", {}),
        ("users", {"ask_number": True, "target_number": 1}),
        ("witnesses", {}),
    ]
