"""Splitting and merging a paper's deposits (kg issue #138). Adding deposits goes through
MineralSiteService.create, so this needs Postgres: it runs against the
configured kgrel database and is skipped when that isn't reachable."""

from __future__ import annotations

from pathlib import Path

import minmodkg.models.kgrel.base
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from minmodkg.api.dependencies import get_current_user, get_paper_service
from minmodkg.api.models.public_mineral_site import InputPublicMineralSite
from minmodkg.api.routers import paper as paper_router
from minmodkg.etl.kgrel_entity import EntityDeserFn
from minmodkg.models.kgrel.event import EventLog
from minmodkg.models.kgrel.mineral_site import MineralSite
from minmodkg.models.kgrel.paper import Paper
from minmodkg.models.kgrel.sample import Sample
from minmodkg.models.kgrel.sample_element import replace_sample_elements
from minmodkg.services.mineral_site import MineralSiteService
from minmodkg.services.paper import PaperService
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

USER = "https://minmod.isi.edu/users/u/curator"
PAPER_ID = "2016_Frenzel_etal"
OTHER_SOURCE = "https://example.org/deposits"
ENTITY_FILES = [
    "commodity",
    "commodity_form",
    "crs",
    "data_source",
    "unit",
    "category",
    "deposit_type",
    "country",
    "state_or_province",
]


class FakeUser:
    def get_uri(self) -> str:
        return USER


@pytest.fixture
def engine():
    eng = minmodkg.models.kgrel.base.engine
    try:
        minmodkg.models.kgrel.base.create_db_and_tables()
    except OperationalError:
        pytest.skip("no Postgres for kgrel")
    entity_dir = Path(__file__).parent.parent / "resources/kgdata/entities"
    with Session(eng) as session:
        for tbl in reversed(minmodkg.models.kgrel.base.Base.metadata.sorted_tables):
            session.execute(tbl.delete())
        for file in ENTITY_FILES:
            session.bulk_save_objects(
                EntityDeserFn.read_file(entity_dir / f"{file}.csv")
            )
        session.add(
            Paper(
                paper_id=PAPER_ID,
                source_id=f"https://doi.org/{PAPER_ID}",
                doi=PAPER_ID,
                title=None,
                authors=None,
                journal=None,
                year=None,
                url=None,
                file=f"{PAPER_ID}.jsonld",
                modified_at=0,
            )
        )
        session.commit()
    return eng


@pytest.fixture
def client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(paper_router.router)
    app.dependency_overrides[get_paper_service] = lambda: PaperService(engine)
    app.dependency_overrides[get_current_user] = lambda: FakeUser()
    client = TestClient(app)
    client.engine = engine
    return client


@pytest.fixture
def star(engine, client) -> dict:
    """The paper's "Star Mine" deposit with samples s-0..s-2, in one MinMod
    deposit group with a site from another source."""
    resp = client.post(f"/papers/{PAPER_ID}/deposits", json={"name": "Star Mine"})
    assert resp.status_code == 201, resp.text
    site = resp.json()

    other = InputPublicMineralSite(
        source_id=OTHER_SOURCE,
        record_id="star",
        name="Star Mine",
        created_by=USER,
        dedup_site_uri=site["dedup_site_uri"],
    )
    MineralSiteService(engine).create(other.to_kgrel(USER))

    site["samples"] = add_samples(engine, site["id"], ["s-0", "s-1", "s-2"])
    return site


@pytest.fixture
def east(client, star) -> dict:
    """The paper's "Star Mine East" deposit with samples e-0 and e-1, in one
    MinMod deposit group with a site from another source."""
    resp = client.post(f"/papers/{PAPER_ID}/deposits", json={"name": "Star Mine East"})
    assert resp.status_code == 201, resp.text
    site = resp.json()
    other = InputPublicMineralSite(
        source_id=OTHER_SOURCE,
        record_id="east",
        name="Star Mine East",
        created_by=USER,
        dedup_site_uri=site["dedup_site_uri"],
    )
    MineralSiteService(client.engine).create(other.to_kgrel(USER))
    site["samples"] = add_samples(client.engine, site["id"], ["e-0", "e-1"])
    return site


def add_samples(engine, site_id: str, keys: list[str]) -> dict[str, str]:
    with Session(engine, expire_on_commit=False) as session:
        rows = []
        for key in keys:
            sample = Sample.from_raw_sample(
                {
                    "sample_id": key,
                    "mineral_site_id": site_id,
                    "analyses": [{"analysis_id": "an-1", "elements": []}],
                }
            )
            sample.modified_at = 0
            rows.append(sample)
        session.add_all(rows)
        session.flush()
        replace_sample_elements(session, rows)
        session.commit()
    return {s.sample_id: s.public_id for s in rows}


def split(client: TestClient, site_id: str, body: dict):
    return client.post(f"/papers/{PAPER_ID}/deposits/{site_id}/split", json=body)


def merge(client: TestClient, body: dict):
    return client.post(f"/papers/{PAPER_ID}/deposits/merge", json=body)


def sites(engine) -> dict[str, MineralSite]:
    with Session(engine, expire_on_commit=False) as session:
        return {s.record_id: s for s in session.execute(select(MineralSite)).scalars()}


def live_samples(engine) -> dict[str, list[str]]:
    with Session(engine) as session:
        out: dict[str, list[str]] = {}
        for s in session.execute(
            select(Sample).where(Sample.is_deleted.is_(False))
        ).scalars():
            out.setdefault(s.mineral_site_id, []).append(s.sample_id)
    return {k: sorted(v) for k, v in out.items()}


def event_types(engine) -> list[str]:
    with Session(engine) as session:
        return list(
            session.execute(select(EventLog.type).order_by(EventLog.id)).scalars()
        )


class TestSplit:
    def test_keep(self, engine, client, star):
        events_before = len(event_types(engine))
        resp = split(
            client,
            star["id"],
            {
                "keep": {"name": "Star Mine North"},
                "new": [
                    {"name": "Star Mine South", "sample_ids": [star["samples"]["s-1"]]}
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["kept"] == star["id"] and out["removed"] is None
        (part,) = out["new"]

        by_record = sites(engine)
        original = by_record["star-mine"]
        assert original.name == "Star Mine North" and not original.is_deleted
        # the original left the group; the other source's site stays in it
        assert original.dedup_site_id != by_record["star"].dedup_site_id
        assert by_record["star-mine-south"].site_id == part["id"]
        assert live_samples(engine) == {
            star["id"]: ["s-0", "s-2"],
            part["id"]: ["s-1"],
        }
        assert part["moved"][0]["from"] == star["samples"]["s-1"]
        assert event_types(engine)[events_before:] == [
            "same-as:update",
            "site:update",
            "site:add",
            "sample:add",
            "sample:update",
        ]

    def test_without_keep_removes_the_original(self, engine, client, star):
        s = star["samples"]
        resp = split(
            client,
            star["id"],
            {
                "new": [
                    {"name": "Star A", "sample_ids": [s["s-0"], s["s-1"]]},
                    {"name": "Star B", "sample_ids": [s["s-2"]]},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["kept"] is None and out["removed"] == star["id"]

        by_record = sites(engine)
        assert by_record["star-mine"].is_deleted
        assert by_record["star-mine"].deleted_by == USER
        assert live_samples(engine) == {
            by_record["star-a"].site_id: ["s-0", "s-1"],
            by_record["star-b"].site_id: ["s-2"],
        }

    def test_without_keep_every_sample_must_be_assigned(self, engine, client, star):
        before = sites(engine)
        resp = split(
            client,
            star["id"],
            {"new": [{"name": "Star A", "sample_ids": [star["samples"]["s-0"]]}]},
        )
        assert resp.status_code == 400
        assert "not assigned" in resp.json()["detail"]
        assert sites(engine).keys() == before.keys()
        assert not sites(engine)["star-mine"].is_deleted

    def test_part_can_join_the_old_group(self, engine, client, star):
        resp = split(
            client,
            star["id"],
            {
                "keep": {"name": "Star Mine North"},
                "new": [
                    {
                        "name": "Star Mine South",
                        "dedup_site_uri": star["dedup_site_uri"],
                        "sample_ids": [],
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        by_record = sites(engine)
        assert by_record["star-mine-south"].dedup_site_id == (
            by_record["star"].dedup_site_id
        )
        assert by_record["star-mine"].dedup_site_id != by_record["star"].dedup_site_id

    def test_conflict_writes_nothing(self, engine, client, star):
        group = sites(engine)["star"].dedup_site_id
        events_before = event_types(engine)
        resp = split(
            client,
            star["id"],
            {"keep": {"name": "Star Mine"}, "new": [{"name": "Star Mine"}]},
        )
        assert resp.status_code == 409
        resp = split(
            client,
            star["id"],
            {"keep": {"name": "Star Mine"}, "new": [{"name": "A"}, {"name": "a"}]},
        )
        assert resp.status_code == 409
        assert sites(engine)["star-mine"].dedup_site_id == group
        assert event_types(engine) == events_before

    def test_sample_must_be_on_the_deposit(self, client, star):
        resp = split(
            client,
            star["id"],
            {
                "keep": {"name": "Star Mine"},
                "new": [{"name": "A", "sample_ids": ["x"]}],
            },
        )
        assert resp.status_code == 404

    def test_removed_deposit_cannot_be_split(self, client, star):
        s = star["samples"]
        resp = split(
            client,
            star["id"],
            {"new": [{"name": "A", "sample_ids": [s["s-0"], s["s-1"], s["s-2"]]}]},
        )
        assert resp.status_code == 200, resp.text
        resp = split(client, star["id"], {"new": [{"name": "B"}]})
        assert resp.status_code == 400


class TestMerge:
    def test_into_existing(self, engine, client, star, east):
        events_before = len(event_types(engine))
        resp = merge(
            client,
            {
                "site_ids": [east["id"], star["id"]],
                "target": east["id"],
                "site": {"name": "Star Mine (all)"},
            },
        )
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert out["id"] == east["id"] and out["removed"] == [star["id"]]
        assert len(out["moved"]) == 3

        by_record = sites(engine)
        assert by_record["star-mine-east"].name == "Star Mine (all)"
        assert by_record["star-mine"].is_deleted
        # the removed deposit left its group; the other source's site stays in it
        assert by_record["star-mine"].dedup_site_id != by_record["star"].dedup_site_id
        assert live_samples(engine) == {east["id"]: ["e-0", "e-1", "s-0", "s-1", "s-2"]}
        assert event_types(engine)[events_before:] == [
            "same-as:update",
            "site:update",
            *["sample:add", "sample:update"] * 3,
            "site:update",
        ]

    def test_target_without_site_is_unchanged(self, engine, client, star, east):
        resp = merge(
            client, {"site_ids": [star["id"], east["id"]], "target": star["id"]}
        )
        assert resp.status_code == 200, resp.text
        by_record = sites(engine)
        assert by_record["star-mine"].name == "Star Mine"
        assert not by_record["star-mine"].is_deleted
        assert by_record["star-mine-east"].is_deleted
        assert live_samples(engine) == {star["id"]: ["e-0", "e-1", "s-0", "s-1", "s-2"]}

    def test_into_new_joining_an_old_group(self, engine, client, star, east):
        resp = merge(
            client,
            {
                "site_ids": [star["id"], east["id"]],
                "site": {
                    "name": "Star Mine Joined",
                    "dedup_site_uri": star["dedup_site_uri"],
                },
            },
        )
        assert resp.status_code == 200, resp.text
        out = resp.json()
        assert sorted(out["removed"]) == sorted([star["id"], east["id"]])

        by_record = sites(engine)
        new = next(s for s in by_record.values() if s.site_id == out["id"])
        assert new.record_id == "star-mine-joined" and not new.is_deleted
        assert new.dedup_site_id == by_record["star"].dedup_site_id
        assert (
            by_record["star-mine"].is_deleted and by_record["star-mine-east"].is_deleted
        )
        assert live_samples(engine) == {out["id"]: ["e-0", "e-1", "s-0", "s-1", "s-2"]}

    def test_same_sample_id_conflicts(self, engine, client, star, east):
        add_samples(engine, east["id"], ["s-0"])
        events_before = event_types(engine)
        resp = merge(
            client, {"site_ids": [star["id"], east["id"]], "target": star["id"]}
        )
        assert resp.status_code == 409
        assert not sites(engine)["star-mine-east"].is_deleted
        assert event_types(engine) == events_before

    @pytest.mark.parametrize(
        "body, code",
        [
            ({"site_ids": ["A", "B"], "target": "C"}, 400),
            ({"site_ids": ["A", "B"]}, 400),
            ({"site_ids": ["A", "A"], "target": "A"}, 400),
        ],
    )
    def test_bad_requests(self, client, star, east, body, code):
        ids = {"A": star["id"], "B": east["id"], "C": "site__nope"}
        body = {
            **body,
            "site_ids": [ids[i] for i in body["site_ids"]],
            **({"target": ids[body["target"]]} if "target" in body else {}),
        }
        assert merge(client, body).status_code == code

    def test_only_target_is_refused(self, client, star):
        resp = merge(client, {"site_ids": [star["id"]], "target": star["id"]})
        assert resp.status_code == 400

    def test_other_sources_site_is_not_a_deposit(self, engine, client, star):
        other = sites(engine)["star"].site_id
        resp = merge(client, {"site_ids": [star["id"], other], "target": star["id"]})
        assert resp.status_code == 404


def state(engine) -> dict:
    """The live sites with their name and MinMod deposit group, and the live
    samples of each."""
    live = {
        s.site_id: (s.name, s.dedup_site_id)
        for s in sites_list(engine)
        if not s.is_deleted
    }
    with Session(engine) as session:
        samples: dict[str, list[str]] = {}
        for sid, pid in session.execute(
            select(Sample.mineral_site_id, Sample.public_id).where(
                Sample.is_deleted.is_(False)
            )
        ):
            samples.setdefault(sid, []).append(pid)
    return {"sites": live, "samples": {k: sorted(v) for k, v in samples.items()}}


def sites_list(engine) -> list[MineralSite]:
    with Session(engine, expire_on_commit=False) as session:
        return list(session.execute(select(MineralSite)).scalars())


def group_uri(star: dict, engine, record_id: str) -> str:
    """The dedup_site_uri of the MinMod deposit group a site is in now."""
    ns = star["dedup_site_uri"].rsplit("/", 1)[0]
    return f"{ns}/{sites(engine)[record_id].dedup_site_id}"


class TestUndo:
    def test_merge_undoes_split(self, engine, client, star):
        before = state(engine)
        s = star["samples"]
        resp = split(
            client,
            star["id"],
            {
                "keep": {"name": "Star Mine North"},
                "new": [{"name": "Star Mine South", "sample_ids": [s["s-1"]]}],
            },
        )
        assert resp.status_code == 200, resp.text
        part = resp.json()["new"][0]["id"]

        resp = merge(
            client,
            {
                "site_ids": [star["id"], part],
                "target": star["id"],
                "site": {
                    "name": "Star Mine",
                    "dedup_site_uri": group_uri(star, engine, "star"),
                },
            },
        )
        assert resp.status_code == 200, resp.text
        assert state(engine) == before

    def test_merge_undoes_split_without_keep(self, engine, client, star):
        before = state(engine)
        s = star["samples"]
        resp = split(
            client,
            star["id"],
            {
                "new": [
                    {"name": "Star A", "sample_ids": [s["s-0"], s["s-1"]]},
                    {"name": "Star B", "sample_ids": [s["s-2"]]},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        parts = [p["id"] for p in resp.json()["new"]]

        resp = merge(
            client,
            {
                "site_ids": parts,
                "site": {
                    "name": "Star Mine",
                    "dedup_site_uri": group_uri(star, engine, "star"),
                },
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == star["id"]
        assert state(engine) == before

    def test_split_undoes_merge(self, engine, client, star, east):
        before = state(engine)
        resp = merge(
            client,
            {
                "site_ids": [star["id"], east["id"]],
                "target": star["id"],
                "site": {"name": "Star Mine (all)"},
            },
        )
        assert resp.status_code == 200, resp.text
        moved = {m["from"]: m["to"] for m in resp.json()["moved"]}

        resp = split(
            client,
            star["id"],
            {
                "keep": {
                    "name": "Star Mine",
                    "dedup_site_uri": group_uri(star, engine, "star"),
                },
                "new": [
                    {
                        "name": "Star Mine East",
                        "dedup_site_uri": group_uri(star, engine, "east"),
                        "sample_ids": [moved[i] for i in east["samples"].values()],
                    }
                ],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["new"][0]["id"] == east["id"]
        assert state(engine) == before

    def test_split_undoes_merge_into_new(self, engine, client, star, east):
        before = state(engine)
        resp = merge(
            client,
            {"site_ids": [star["id"], east["id"]], "site": {"name": "Star Joined"}},
        )
        assert resp.status_code == 200, resp.text
        joined = resp.json()["id"]
        moved = {m["from"]: m["to"] for m in resp.json()["moved"]}

        resp = split(
            client,
            joined,
            {
                "new": [
                    {
                        "name": "Star Mine",
                        "dedup_site_uri": group_uri(star, engine, "star"),
                        "sample_ids": [moved[i] for i in star["samples"].values()],
                    },
                    {
                        "name": "Star Mine East",
                        "dedup_site_uri": group_uri(star, engine, "east"),
                        "sample_ids": [moved[i] for i in east["samples"].values()],
                    },
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        assert state(engine) == before

    def test_live_deposit_is_not_brought_back(self, client, star, east):
        resp = split(
            client,
            star["id"],
            {"keep": {"name": "Star Mine"}, "new": [{"name": "Star Mine East"}]},
        )
        assert resp.status_code == 409
