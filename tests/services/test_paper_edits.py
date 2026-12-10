"""Moving samples between a paper's deposits, and hiding removed deposits,
samples, analyses and elements from paper reads (kg issue #138). Docker-free,
on in-memory SQLite like test_paper_search; adding a deposit goes through
MineralSiteService.create, which needs Postgres, so it isn't covered here."""

from __future__ import annotations

import minmodkg.models.kgrel.dedup_mineral_site  # noqa: F401 -- see test_sample
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from minmodkg.api.dependencies import get_current_user, get_paper_service
from minmodkg.api.routers import paper as paper_router
from minmodkg.models.kg.base import NS_GCO
from minmodkg.models.kgrel.base import Base
from minmodkg.models.kgrel.event import EventLog
from minmodkg.models.kgrel.mineral_site import MineralSite
from minmodkg.models.kgrel.paper import Paper
from minmodkg.models.kgrel.sample import Sample
from minmodkg.models.kgrel.sample_element import (
    SampleElement,
    replace_sample_elements,
)
from minmodkg.models.kgrel.views.mineral_inventory_view import MineralInventoryView
from minmodkg.services.paper import PaperService
from minmodkg.transformations import make_sample_id
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from tests.services.test_paper_search import make_site

USER = "https://minmod.isi.edu/users/u/curator"

# paper -> site -> (removed?, samples as (sample_id, Ga grade))
PAPERS = {
    "2004_Ono_etal": {
        "ono_a": (False, [("a-0", 5.0), ("a-1", None)]),
        "ono_b": (False, [("a-1", None), ("b-0", None)]),
        "ono_c": (True, [("c-0", 7.0)]),
    },
    "2011_Ye_etal": {"ye_a": (False, [("y-0", None)])},
}


def site_id(record_id: str) -> str:
    return f"site__{record_id}"


def sample_id(record_id: str, key: str) -> str:
    return make_sample_id(site_id(record_id), key)


class FakeUser:
    def get_uri(self) -> str:
        return USER


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(
        eng,
        tables=[
            MineralSite.__table__,
            MineralInventoryView.__table__,
            Sample.__table__,
            SampleElement.__table__,
            EventLog.__table__,
            Paper.__table__,
        ],
    )
    with Session(eng) as session:
        for paper_id, sites in PAPERS.items():
            session.add(
                Paper(
                    paper_id=paper_id,
                    source_id=f"https://doi.org/{paper_id}",
                    doi=paper_id,
                    title=None,
                    authors=None,
                    journal=None,
                    year=None,
                    url=None,
                    file=f"{paper_id}.jsonld",
                    modified_at=0,
                )
            )
            for record_id, (removed, samples) in sites.items():
                site = make_site(paper_id, record_id)
                site.is_deleted = removed
                session.add(site)
                session.flush()
                rows = []
                for key, grade in samples:
                    elements = [{"label": "Ga", "grade": grade}] if grade else []
                    sample = Sample.from_raw_sample(
                        {
                            "sample_id": key,
                            "mineral_site_id": site.site_id,
                            "analyses": [{"analysis_id": "an-1", "elements": elements}],
                        }
                    )
                    sample.modified_at = 0
                    rows.append(sample)
                session.add_all(rows)
                session.flush()
                replace_sample_elements(session, rows)
        session.commit()
    return eng


@pytest.fixture
def client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(paper_router.router)
    app.dependency_overrides[get_paper_service] = lambda: PaperService(engine)
    app.dependency_overrides[get_current_user] = lambda: FakeUser()
    return TestClient(app)


def move(client: TestClient, paper_id: str, ids: list[str], target: str):
    return client.post(
        f"/papers/{paper_id}/samples/move",
        json={"sample_ids": ids, "target_site_id": target},
    )


def sample(engine, public_id: str) -> Sample:
    with Session(engine, expire_on_commit=False) as session:
        return session.execute(
            select(Sample).where(Sample.public_id == public_id)
        ).scalar_one()


def sample_keys(client: TestClient, **params) -> list[str]:
    resp = client.get("/papers/2004_Ono_etal/samples", params=params)
    assert resp.status_code == 200, resp.text
    return sorted(
        f"{s['mineral_site_id']}/{s['sample_id']}" for s in resp.json()["items"]
    )


class TestMove:
    def test_copies_to_target_and_removes_original(self, client, engine):
        old_id = sample_id("ono_a", "a-0")
        resp = move(client, "2004_Ono_etal", [old_id], site_id("ono_b"))
        assert resp.status_code == 200, resp.text
        new_id = sample_id("ono_b", "a-0")
        assert resp.json() == {"moved": [{"from": old_id, "to": new_id}]}

        old, new = sample(engine, old_id), sample(engine, new_id)
        assert (old.is_deleted, old.deleted_by) == (True, USER)
        assert not new.is_deleted and new.mineral_site_id == site_id("ono_b")
        assert new.analyses == old.analyses
        assert new.edit_history[-1].changed_properties == [NS_GCO.uristr("has_sample")]
        assert new.edit_history[-1].updated_by == USER

        with Session(engine) as session:
            events = [e.type for e in session.execute(select(EventLog)).scalars()]
            elements = session.execute(
                select(SampleElement.site_id).where(SampleElement.element == "Ga")
            ).all()
        assert sorted(events) == ["sample:add", "sample:update"]
        # Ga moved to the target; the removed original has no row. c-0 keeps
        # its row: only its deposit is removed, which searches filter instead
        assert sorted(elements) == [(site_id("ono_b"),), (site_id("ono_c"),)]

    def test_reads_show_the_sample_under_the_target(self, client):
        move(client, "2004_Ono_etal", [sample_id("ono_a", "a-0")], site_id("ono_b"))
        assert sample_keys(client) == [
            "site__ono_a/a-1",
            "site__ono_b/a-0",
            "site__ono_b/a-1",
            "site__ono_b/b-0",
        ]

    def test_moving_back_reuses_the_old_record(self, client, engine):
        there = move(
            client, "2004_Ono_etal", [sample_id("ono_a", "a-0")], site_id("ono_b")
        ).json()["moved"][0]["to"]
        resp = move(client, "2004_Ono_etal", [there], site_id("ono_a"))
        assert resp.status_code == 200, resp.text
        assert resp.json()["moved"][0]["to"] == sample_id("ono_a", "a-0")
        assert not sample(engine, sample_id("ono_a", "a-0")).is_deleted
        assert sample(engine, there).is_deleted
        with Session(engine) as session:
            n = session.execute(
                select(Sample).where(Sample.public_id == sample_id("ono_a", "a-0"))
            ).all()
        assert len(n) == 1

    def test_all_or_nothing(self, client, engine):
        # a-1 is already live on ono_b, so neither sample moves
        resp = move(
            client,
            "2004_Ono_etal",
            [sample_id("ono_a", "a-0"), sample_id("ono_a", "a-1")],
            site_id("ono_b"),
        )
        assert resp.status_code == 409, resp.text
        assert not sample(engine, sample_id("ono_a", "a-0")).is_deleted
        with Session(engine) as session:
            assert session.execute(select(EventLog)).first() is None

    @pytest.mark.parametrize(
        "ids, target, code",
        [
            # a sample or target of another paper
            ([sample_id("ye_a", "y-0")], site_id("ono_b"), 404),
            ([sample_id("ono_a", "a-0")], site_id("ye_a"), 404),
            # the target is removed
            ([sample_id("ono_a", "a-0")], site_id("ono_c"), 400),
            # already on the target
            ([sample_id("ono_b", "b-0")], site_id("ono_b"), 400),
            # listed twice, or nothing listed
            ([sample_id("ono_a", "a-0")] * 2, site_id("ono_b"), 400),
            ([], site_id("ono_b"), 400),
        ],
    )
    def test_refused(self, client, ids, target, code):
        assert move(client, "2004_Ono_etal", ids, target).status_code == code

    def test_removed_sample_is_refused(self, client):
        old_id = sample_id("ono_a", "a-0")
        move(client, "2004_Ono_etal", [old_id], site_id("ono_b"))
        assert (
            move(client, "2004_Ono_etal", [old_id], site_id("ono_b")).status_code == 400
        )


class TestRemovedHidden:
    def test_samples_of_removed_deposits(self, client):
        assert "site__ono_c/c-0" not in sample_keys(client)
        assert "site__ono_c/c-0" in sample_keys(client, include_deleted=True)

    def test_paper_search_skips_removed_deposits(self, client):
        # c-0 is the only detected Ga outside ono_a
        resp = client.get("/papers", params={"element": "Ga"})
        sites = {s["record_id"] for p in resp.json() for s in p["sites"]}
        assert sites == {"ono_a"}

    def test_removed_analyses_and_elements(self):
        item = {
            "analyses": [
                {"analysis_id": "x", "is_deleted": True, "elements": []},
                {
                    "analysis_id": "y",
                    "elements": [
                        {"label": "Ga", "is_deleted": True},
                        {"label": "Ge"},
                    ],
                },
            ]
        }
        assert paper_router.without_removed(item) == {
            "analyses": [{"analysis_id": "y", "elements": [{"label": "Ge"}]}]
        }
