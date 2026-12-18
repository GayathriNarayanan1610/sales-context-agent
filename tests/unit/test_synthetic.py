"""The golden set must be reproducible and its labels must match its text."""

import json
from pathlib import Path

from sca.synthetic.generator import REQUIREMENTS, SCENARIOS, generate
from tests.support import GOLDEN


def test_generation_is_deterministic(tmp_path: Path) -> None:
    generate(tmp_path / "a", seed=7)
    generate(tmp_path / "b", seed=7)
    for sc in SCENARIOS:
        assert (tmp_path / "a" / f"{sc.key}.json").read_text() == (
            tmp_path / "b" / f"{sc.key}.json"
        ).read_text()


def test_committed_golden_set_matches_generator(tmp_path: Path) -> None:
    generate(tmp_path, seed=7)
    for sc in SCENARIOS:
        assert (tmp_path / f"{sc.key}.json").read_text() == (
            GOLDEN / f"{sc.key}.json"
        ).read_text(), (
            "golden set drifted from the generator: run `sca gen-data` and review the diff"
        )


def test_labelled_text_is_present_in_threads() -> None:
    for sc in SCENARIOS:
        g = json.loads((GOLDEN / f"{sc.key}.json").read_text())
        text = " ".join(m["body"] for m in g["threads"][0]["messages"])
        for r in g["labels"]["requirements"]:
            assert REQUIREMENTS[r["id"]][0] in text
        for dm in g["labels"]["decision_makers"]:
            assert dm["name"] in text and dm["title"] in text
        if g["labels"]["budget"]:
            assert f"{g['labels']['budget']['amount']:,.0f}" in text
