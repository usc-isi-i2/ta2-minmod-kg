from __future__ import annotations

import json
import sys
from pathlib import Path

from minmodkg.etl.geochem_drop import Drop, PaperBundle
from minmodkg.etl.geochem_ingest import has_edits, needs_review, plan
from minmodkg.etl.geochem_refresh import read_delivered, record_delivered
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
            bundle(drop_dir, "A", "10.1/a", deposits=[]),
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


def test_identical_papers_are_left_alone(tmp_path):
    loaded = tmp_path / "jsonld"
    drop_dir = tmp_path / "drop"
    b = bundle(drop_dir, "A", "10.1/a")
    (loaded / b.jsonld.name).parent.mkdir(parents=True)
    (loaded / b.jsonld.name).write_bytes(b.jsonld.read_bytes())

    p = plan(Drop(bundles=[b], excluded={}), loaded, frozenset())

    assert p.unchanged == ["A"] and p.targets == {} and p.held == {}


def test_reload_loads_an_identical_paper_again(tmp_path):
    loaded = tmp_path / "jsonld"
    drop_dir = tmp_path / "drop"
    b = bundle(drop_dir, "A", "10.1/a")
    (loaded / b.jsonld.name).parent.mkdir(parents=True)
    (loaded / b.jsonld.name).write_bytes(b.jsonld.read_bytes())

    p = plan(Drop(bundles=[b], excluded={}), loaded, frozenset(), frozenset({"A"}))

    assert p.reloaded == ["A"] and p.replaced == [] and p.unchanged == []
    assert p.targets == {"A": loaded / b.jsonld.name}


def test_reload_does_not_overwrite_changes_on_dev(tmp_path):
    loaded = tmp_path / "jsonld"
    path = write(loaded / "geochem_A.canonical.jsonld", paper_id="A", paper_doi="1")
    record_delivered(loaded, [path])
    edited = json.dumps({"paper_id": "A", "paper_doi": "1", "deposits": [{}]})
    path.write_text(edited)
    drop_dir = tmp_path / "drop"
    b = bundle(drop_dir, "A", "1")
    b.jsonld.write_text(edited)

    p = plan(Drop(bundles=[b], excluded={}), loaded, frozenset(), frozenset({"A"}))

    assert list(p.held) == ["A"] and "changed on dev" in p.held["A"]
    assert p.reloaded == [] and p.targets == {}


def test_changes_on_dev_found_by_the_delivered_digest(tmp_path):
    loaded = tmp_path / "jsonld"
    # delivered as is, then a site added on dev: no edit_history, new digest
    changed = write(loaded / "geochem_A.canonical.jsonld", paper_id="A", paper_doi="1")
    untouched = write(
        loaded / "geochem_B.canonical.jsonld", paper_id="B", paper_doi="2"
    )
    record_delivered(loaded, [changed, untouched])
    write(changed, paper_id="A", paper_doi="1", deposits=[{"name": "new site"}])
    drop_dir = tmp_path / "drop"
    drop = Drop(
        bundles=[
            bundle(drop_dir, "A", "1", deposits=[]),
            bundle(drop_dir, "B", "2", deposits=[]),
        ],
        excluded={},
    )

    p = plan(drop, loaded, frozenset())

    assert list(p.held) == ["A"] and "changed on dev" in p.held["A"]
    assert p.replaced == ["B"]

    record_delivered(loaded, [untouched])
    assert set(read_delivered(loaded)) == {
        "geochem_A.canonical.jsonld",
        "geochem_B.canonical.jsonld",
    }
