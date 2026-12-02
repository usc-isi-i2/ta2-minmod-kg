from __future__ import annotations

import json
import sys
from pathlib import Path

from minmodkg.etl.geochem_drop import Drop, PaperBundle
from minmodkg.etl.geochem_ingest import has_edits, needs_review, plan
from minmodkg.etl.geochem_watch import process, ready_drops


def write(path: Path, **doc) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


def bundle(drop_dir: Path, paper_id: str, doi: str | None, **doc) -> PaperBundle:
    path = write(
        drop_dir / f"geochem_{paper_id}.canonical.jsonld",
        paper_id=paper_id,
        paper_doi=doi,
        **doc,
    )
    return PaperBundle(paper_id=paper_id, jsonld=path, doi=doi, title=None)


def test_has_edits_looks_anywhere_in_the_document():
    assert has_edits({"deposits": [{"samples": [{"edit_history": [{"by": "x"}]}]}]})
    assert not has_edits({"deposits": [{"edit_history": []}]})


def test_plan_adds_replaces_and_holds_back(tmp_path):
    loaded = tmp_path / "jsonld"
    write(loaded / "geochem_A.canonical.jsonld", paper_id="A", paper_doi="10.1/a")
    write(
        loaded / "sub/geochem_B.canonical.jsonld",
        paper_id="B",
        paper_doi="10.1/b",
        deposits=[{"edit_history": [{"updated_by": "someone"}]}],
    )
    write(
        loaded / "geochem_C.canonical.jsonld",
        paper_id="C",
        paper_doi="10.1/c",
        deposits=[{"edit_history": [{"updated_by": "someone"}]}],
    )
    write(loaded / "geochem_D.canonical.jsonld", paper_id="D", paper_doi="10.1/d")
    drop_dir = tmp_path / "drop"
    drop = Drop(
        bundles=[
            bundle(drop_dir, "A", "10.1/a"),
            bundle(drop_dir, "B", "10.1/b"),
            bundle(drop_dir, "C", "10.1/c"),
            bundle(drop_dir, "D2", "10.1/d"),
            bundle(drop_dir, "E", "10.1/e"),
        ],
        excluded={},
    )
    drop.bundles.append(
        PaperBundle(
            paper_id="F",
            jsonld=write(drop_dir / "geochem_F.canonical.jsonld", paper_doi="10.1/f"),
            doi="10.1/f",
            title=None,
        )
    )

    p = plan(drop, loaded, frozenset({"C"}))

    assert p.replaced == ["A", "C"]
    assert p.targets == {
        "A": loaded / "geochem_A.canonical.jsonld",
        "C": loaded / "geochem_C.canonical.jsonld",
        "E": loaded / "geochem_E.canonical.jsonld",
    }
    assert set(p.held) == {"B", "D2", "F"}
    assert "--replace-edited B" in p.held["B"]
    assert "already loaded as D" in p.held["D2"]
    assert p.held["F"] == "no paper_id in the JSON-LD"


def test_strict_review_names_everything_that_needs_a_look(tmp_path):
    with_workbook = bundle(tmp_path, "A", "10.1/a")
    with_workbook.workbook = tmp_path / "extraction_A.xlsx"
    drop = Drop(
        bundles=[with_workbook, bundle(tmp_path, "B", "10.1/b")],
        excluded={"C": "DOI 10.1/c is shared with D"},
    )
    p = plan(drop, tmp_path / "empty", frozenset())
    p.held["E"] = "edited on dev"

    assert needs_review(drop, p) == [
        "E: edited on dev",
        "C: DOI 10.1/c is shared with D",
        "B: no extraction workbook",
    ]


def test_watcher_files_drops_by_outcome(tmp_path):
    for name in ("ok", "held", "bad", "copying"):
        (tmp_path / "inbox" / name).mkdir(parents=True)
    for name in ("ok", "held", "bad"):
        (tmp_path / "inbox" / name / "READY").touch()
    for state in ("processing", "processed", "held", "failed"):
        (tmp_path / state).mkdir()
    # exits by the drop's name: 0 for ok, 3 (needs review) for held, 1 otherwise
    script = (
        "import sys; name = sys.argv[1].rsplit('_', 1)[-1]; print('ran', name); "
        "sys.exit({'ok': 0, 'held': 3}.get(name, 1))"
    )

    assert {d.name for d in ready_drops(tmp_path)} == {"ok", "held", "bad"}
    done = {
        d.name: process(d, tmp_path, [sys.executable, "-c", script])
        for d in ready_drops(tmp_path)
    }

    assert done["ok"].parent == tmp_path / "processed"
    assert done["held"].parent == tmp_path / "held"
    assert done["bad"].parent == tmp_path / "failed"
    assert (done["ok"] / "log.txt").read_text() == "ran ok\n"
    assert [d.name for d in (tmp_path / "inbox").iterdir()] == ["copying"]
    assert list((tmp_path / "processing").iterdir()) == []
