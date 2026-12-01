from __future__ import annotations

import copy
from pathlib import Path

import pytest
import serde.json
from minmodkg.etl.kgrel_entity import EntityDeserFn
from minmodkg.etl.mineral_site import MergeFn
from minmodkg.misc.site_corrections import SOURCE, SiteCorrections
from minmodkg.models.kg.mineral_site import MineralSiteIdent
from minmodkg.models.kgrel.mineral_site import MineralSiteAndInventory
from statickg.models.file_and_path import BaseType, InputFile, RelPath

RESOURCE_DIR = Path(__file__).parent.parent / "resources"
MR = "https://minmod.isi.edu/resource/"
HEADER = "source_id,record_id,field,old_value,new_value,note\n"

TAGAUNG_SOURCE = "https://doi.org/10.5382/econgeo.4950"
BAFEX_SOURCE = "https://api.cdr.land/v1/docs/documents"
BAFEX_RECORD = "02565ff6cb99aa7ed67aeef0dc998626098054c0d81e26bceca582b53a1153e85f"
ROWS = HEADER + (
    f"{TAGAUNG_SOURCE},Tagaung Taung,location,POINT(23.63453 96.16317),"
    f'POINT(96.16317 23.63453),"Swapped in the source; WKT is POINT(lon lat)."\n'
    f"{BAFEX_SOURCE},{BAFEX_RECORD},state_or_province,{MR}Q5890,,"
    f"Gauteng is far from the site.\n"
)


def cand(qid: str, observed: str = "x") -> dict:
    return {
        "source": "extractor",
        "confidence": 1.0,
        "observed_name": observed,
        "normalized_uri": MR + qid,
    }


def tagaung() -> dict:
    return {
        "source_id": TAGAUNG_SOURCE,
        "record_id": "Tagaung Taung",
        "name": "Tagaung Taung",
        "created_by": "https://minmod.isi.edu/users/s/usc",
        "modified_at": "2024-09-20T00:00:00Z",
        "location_info": {
            "location": "POINT(23.63453 96.16317)",
            "crs": cand("Q701", "EPSG:4326"),
            "country": [cand("Q1149", "Myanmar")],
        },
    }


def bafex() -> dict:
    return {
        "source_id": BAFEX_SOURCE,
        "record_id": BAFEX_RECORD,
        "name": "BAFEX",
        "created_by": "https://minmod.isi.edu/users/s/inferlink",
        "modified_at": "2024-09-20T00:00:00Z",
        "location_info": {
            "location": "POINT(17.0833 -29.25)",
            "crs": cand("Q701", "EPSG:4326"),
            "country": [cand("Q1150", "Namibia"), cand("Q1204", "South Africa")],
            "state_or_province": [cand("Q5890", "Gauteng Province")],
        },
    }


@pytest.fixture
def corrections(tmp_path: Path) -> SiteCorrections:
    path = tmp_path / "site.csv"
    path.write_text(ROWS)
    return SiteCorrections.from_file(path)


def test_a_swapped_location_is_replaced(corrections):
    s = tagaung()
    assert len(corrections.apply(s)) == 1
    assert s["location_info"]["location"] == "POINT(96.16317 23.63453)"


def test_a_state_is_cleared_and_the_countries_kept(corrections):
    s = bafex()
    assert len(corrections.apply(s)) == 1
    assert s["location_info"]["state_or_province"] == []
    assert [c["normalized_uri"] for c in s["location_info"]["country"]] == [
        MR + "Q1150",
        MR + "Q1204",
    ]


def test_a_state_is_replaced_when_a_new_value_is_given(tmp_path: Path):
    path = tmp_path / "site.csv"
    path.write_text(
        HEADER + f"{BAFEX_SOURCE},{BAFEX_RECORD},state_or_province,"
        f"{MR}Q5890,{MR}Q5893,\n"
    )
    s = bafex()
    SiteCorrections.from_file(path).apply(s)
    assert s["location_info"]["state_or_province"] == [
        {"source": SOURCE, "confidence": 1.0, "normalized_uri": MR + "Q5893"}
    ]


def test_a_record_without_the_old_value_is_left_alone(corrections):
    # the source was fixed, or a curator changed it: never overwritten
    s = tagaung()
    s["location_info"]["location"] = "POINT(96.2 23.6)"
    b = bafex()
    b["location_info"]["state_or_province"] = [cand("Q5893", "Mpumalanga")]
    before = copy.deepcopy([s, b])
    assert corrections.apply(s) == [] and corrections.apply(b) == []
    assert [s, b] == before


def test_other_records_are_untouched(corrections):
    s = tagaung()
    s["record_id"] = "Another Mine"
    before = copy.deepcopy(s)
    assert corrections.apply(s) == []
    assert s == before


@pytest.mark.parametrize(
    "rows",
    [
        "source_id,record_id,field,value\n",
        HEADER + f"{TAGAUNG_SOURCE},Tagaung Taung,name,a,b,\n",
        HEADER + f"{TAGAUNG_SOURCE},Tagaung Taung,location,POINT(1 2),,\n",
        HEADER + f"{TAGAUNG_SOURCE},Tagaung Taung,location,POINT(1 2),not wkt,\n",
        HEADER + f"{BAFEX_SOURCE},{BAFEX_RECORD},state_or_province,Q5890,,\n",
        HEADER + f",{BAFEX_RECORD},state_or_province,{MR}Q5890,,\n",
        HEADER + f"{BAFEX_SOURCE},{BAFEX_RECORD},state_or_province,{MR}Q5890,,\n" * 2,
    ],
)
def test_a_bad_list_is_refused(tmp_path: Path, rows: str):
    path = tmp_path / "site.csv"
    path.write_text(rows)
    with pytest.raises(ValueError):
        SiteCorrections.from_file(path)


def test_a_missing_list_is_empty(tmp_path: Path):
    s = tagaung()
    assert SiteCorrections.from_file(tmp_path / "missing.csv").apply(s) == []
    assert SiteCorrections.from_file(None).apply(s) == []


# ------------------------------------------------- through the merge (MergeFn)


@pytest.fixture(scope="module")
def merged(tmp_path_factory) -> dict[str, MineralSiteAndInventory]:
    root = tmp_path_factory.mktemp("merge")
    entity_dir = root / "entities"
    entity_dir.mkdir()
    for name in ("commodity_form", "crs", "data_source", "state_or_province"):
        records = EntityDeserFn.read_file(RESOURCE_DIR / f"kgdata/entities/{name}.csv")
        serde.json.ser(
            {records[0].__class__.__name__: [r.to_dict() for r in records]},
            entity_dir / f"{name}.json",
        )
    sites = [tagaung(), bafex()]
    relpath = "data/mineral-sites/test/b000.json"
    (root / relpath).parent.mkdir(parents=True)
    serde.json.ser(sites, root / relpath)
    sameas = root / "sameas.json"
    serde.json.ser(
        [
            {
                "site_id": (sid := MineralSiteIdent.from_dict(s).id),
                "dedup_id": "d_" + sid,
            }
            for s in sites
        ],
        sameas,
    )
    listfile = root / "site.csv"
    listfile.write_text(ROWS)

    def infile(path: Path) -> InputFile:
        return InputFile.from_relpath(
            RelPath(BaseType.REPO, root, str(path.relative_to(root)))
        )

    (root / "work").mkdir()
    out = MergeFn(root / "work", entity_dir).invoke(
        infiles=[infile(root / relpath)],
        sameas_file=infile(sameas),
        outfile=root / "out.json",
        corrections_files=[],
        site_corrections_files=[infile(listfile)],
        state_or_province_file=infile(entity_dir / "state_or_province.json"),
    )
    msis = [
        MineralSiteAndInventory.from_dict(x)
        for x in serde.json.deser(out)["MineralSiteAndInventory"]
    ]
    return {m.ms.record_id: m for m in msis}


def test_the_merge_stores_the_corrected_location(merged):
    view = merged["Tagaung Taung"].ms.location_view
    assert (view.lat, view.lon) == (23.63453, 96.16317)


def test_the_merge_drops_the_wrong_state(merged):
    view = merged[BAFEX_RECORD].ms.location_view
    assert not view.state_or_province
    assert sorted(view.country) == ["Q1150", "Q1204"]
