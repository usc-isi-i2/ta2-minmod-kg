from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from minmodkg.etl.geochem_jsonld import (
    USER_URI,
    EntityResolver,
    clean,
    deposit_record_ids,
    deposit_sites,
    dump_paper,
    node_id,
    paper_source_id,
    read_paper_file,
    sample_key,
    write_paper_file,
)
from minmodkg.misc.utils import format_datetime
from minmodkg.models.kg.base import NS_GCO
from minmodkg.models.kg.sample import EditEvent
from minmodkg.models.kgrel.base import engine
from minmodkg.models.kgrel.dedup_mineral_site import DedupMineralSite
from minmodkg.models.kgrel.event import EventLog
from minmodkg.models.kgrel.mineral_site import MineralSite, MineralSiteAndInventory
from minmodkg.models.kgrel.paper import Paper
from minmodkg.models.kgrel.sample import Sample
from minmodkg.models.kgrel.sample_element import (
    SampleElement,
    replace_sample_elements,
)
from minmodkg.models.kgrel.views.mineral_inventory_view import MineralInventoryView
from minmodkg.services.mineral_site import ArgumentError, MineralSiteService
from minmodkg.services.sync.geochem_listener import GeoChemJournal
from minmodkg.transformations import make_sample_id
from minmodkg.typing import InternalID
from sqlalchemy import Engine, distinct, exists, func, or_, select
from sqlalchemy.orm import Session


# paper ids become file names, so keep them to a safe character set
PAPER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")


class PaperConflictError(Exception):
    pass


class NotInPaperError(Exception):
    """A deposit or sample the request names isn't one of the paper's."""


class InvalidMoveError(Exception):
    """A move the current state of the samples or deposits doesn't allow."""


class GroupMoves:
    """MinMod deposit group ids as one request changes them. A group a site
    left goes on under the id of what remains of it, None when nothing does;
    a group a site joined goes on under the joined group's id."""

    def __init__(self):
        self.ids: dict[InternalID, Optional[InternalID]] = {}

    def changed(self, old: InternalID, new: Optional[InternalID]) -> None:
        for k, v in self.ids.items():
            if v == old:
                self.ids[k] = new
        self.ids[old] = new

    def resolve(self, group: InternalID) -> Optional[InternalID]:
        return self.ids.get(group, group)


def requested_group(site: MineralSiteAndInventory) -> Optional[InternalID]:
    """The MinMod deposit group the request puts a site in, taken off the
    site: its dedup id is set by moving it between groups, not by writing it."""
    group = site.ms.dedup_site_id if site.ms.has_dedup_site() else None
    site.ms.dedup_site_id = ""
    return group


@dataclass
class Registration:
    created: bool
    paper: Paper
    sites: list[dict] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)


class PaperService:
    """GeoChem papers; a paper's sites are the geochem-hmi sites sharing its
    source_id."""

    def __init__(self, _engine: Optional[Engine] = None):
        self.engine = _engine or engine

    def paper_site_join(self):
        return (MineralSite.source_id == Paper.source_id) & (
            MineralSite.created_by == USER_URI
        )

    def paper_sites(self, paper: Paper):
        """Conditions selecting the paper's own sites, removed ones included."""
        return (
            MineralSite.source_id == paper.source_id,
            MineralSite.created_by == USER_URI,
        )

    def element_filter(self, element: str, include_bdl: bool, *where):
        """A sample_element row exists for `element`, detected or, with
        `include_bdl`, below detection."""
        cond = [SampleElement.element == element, *where]
        if not include_bdl:
            cond.append(SampleElement.is_bdl.is_(False))
        return exists().where(*cond)

    def find_papers(
        self,
        commodity: Optional[InternalID] = None,
        element: Optional[str] = None,
        include_bdl: bool = False,
        deposit_type: Optional[InternalID] = None,
        country: Optional[InternalID] = None,
        state_or_province: Optional[InternalID] = None,
        dedup_site_id: Optional[InternalID] = None,
        site_id: Optional[InternalID] = None,
        limit: int = 50,
        offset: int = 0,
        return_count: bool = False,
    ) -> tuple[list[tuple[Paper, list[MineralSite]]], Optional[int]]:
        """Papers with a site matching every filter, each with those sites, and
        the number of such papers when `return_count` is set. Deposit type,
        country and state are the dedup site's, as in the editor's search."""
        query = (
            select(Paper, MineralSite)
            .join(MineralSite, self.paper_site_join())
            .where(MineralSite.is_deleted.is_(False))
        )
        if commodity is not None:
            # per site, so it uses the (site_id, commodity) index
            query = query.where(
                exists().where(
                    MineralInventoryView.site_id == MineralSite.id,
                    MineralInventoryView.commodity == commodity,
                )
            )
        if element is not None:
            query = query.where(
                self.element_filter(
                    element, include_bdl, SampleElement.site_id == MineralSite.site_id
                )
            )
        if any(x is not None for x in (deposit_type, country, state_or_province)):
            query = query.join(
                DedupMineralSite, DedupMineralSite.id == MineralSite.dedup_site_id
            )
            if deposit_type is not None:
                query = query.where(DedupMineralSite.top1_deposit_type == deposit_type)
            if country is not None:
                query = query.where(DedupMineralSite.has_country(country))
            if state_or_province is not None:
                query = query.where(
                    DedupMineralSite.has_state_or_province(state_or_province)
                )
        if dedup_site_id is not None:
            query = query.where(MineralSite.dedup_site_id == dedup_site_id)
        if site_id is not None:
            # any site of the same dedup group, whoever created it
            same_group = select(MineralSite.dedup_site_id).where(
                MineralSite.site_id == site_id
            )
            query = query.where(MineralSite.dedup_site_id.in_(same_group))

        page = query.with_only_columns(Paper.paper_id).distinct()
        page = page.order_by(Paper.paper_id).offset(offset)
        if limit > 0:
            page = page.limit(limit)

        with Session(self.engine, expire_on_commit=False) as session:
            total = None
            if return_count:
                total = session.execute(
                    query.with_only_columns(func.count(distinct(Paper.paper_id)))
                ).scalar_one()
            paper_ids = list(session.execute(page).scalars())
            rows = session.execute(
                query.where(Paper.paper_id.in_(paper_ids)).order_by(
                    Paper.paper_id, MineralSite.site_id
                )
            ).all()
        out: dict[str, tuple[Paper, list[MineralSite]]] = {}
        for paper, site in rows:
            out.setdefault(paper.paper_id, (paper, []))[1].append(site)
        return [out[pid] for pid in paper_ids], total

    def find_by_id(self, paper_id: str) -> Optional[Paper]:
        with Session(self.engine, expire_on_commit=False) as session:
            return session.get(Paper, paper_id)

    def last_modified(self, papers: list[Paper]) -> dict[str, int]:
        """When each paper last changed: its load, or a later edit of one of
        its sites or samples."""
        out = {p.paper_id: p.modified_at for p in papers}
        if not out:
            return out
        site_edits = (
            select(Paper.paper_id, func.max(MineralSite.modified_at))
            .join(MineralSite, self.paper_site_join())
            .where(Paper.paper_id.in_(out))
            .group_by(Paper.paper_id)
        )
        sample_edits = (
            select(Paper.paper_id, func.max(Sample.modified_at))
            .join(MineralSite, self.paper_site_join())
            .join(Sample, Sample.mineral_site_id == MineralSite.site_id)
            .where(Paper.paper_id.in_(out))
            .group_by(Paper.paper_id)
        )
        with Session(self.engine) as session:
            for query in (site_edits, sample_edits):
                for paper_id, modified_at in session.execute(query):
                    if modified_at is not None and modified_at > out[paper_id]:
                        out[paper_id] = modified_at
        return out

    def get_sites(
        self,
        paper: Paper,
        element: Optional[str] = None,
        include_bdl: bool = False,
        include_deleted: bool = False,
    ) -> list[tuple[MineralSiteAndInventory, int]]:
        """The paper's sites, each with its number of samples; with `element`,
        only sites with a sample measuring it. Removed sites and samples are
        left out unless `include_deleted`."""
        service = MineralSiteService(self.engine)
        query = service._select_mineral_site().where(*self.paper_sites(paper))
        if not include_deleted:
            query = query.where(MineralSite.is_deleted.is_(False))
        if element is not None:
            query = query.where(
                self.element_filter(
                    element, include_bdl, SampleElement.site_id == MineralSite.site_id
                )
            )
        with Session(self.engine, expire_on_commit=False) as session:
            sites = service._read_mineral_sites(
                session, query.order_by(MineralSite.site_id)
            )
            count = select(Sample.mineral_site_id, func.count()).where(
                Sample.mineral_site_id.in_([s.ms.site_id for s in sites])
            )
            if not include_deleted:
                count = count.where(Sample.is_deleted.is_(False))
            counts = dict(session.execute(count.group_by(Sample.mineral_site_id)).all())
        return [(s, counts.get(s.ms.site_id, 0)) for s in sites]

    def find_samples(
        self,
        paper: Paper,
        site_id: Optional[InternalID] = None,
        element: Optional[str] = None,
        include_bdl: bool = False,
        limit: int = 100,
        offset: int = 0,
        include_deleted: bool = False,
    ) -> tuple[list[Sample], int]:
        """A page of the paper's samples, and the total count. Removed samples,
        and samples of removed sites, are left out unless `include_deleted`."""
        query = (
            select(Sample)
            .join(MineralSite, MineralSite.site_id == Sample.mineral_site_id)
            .where(*self.paper_sites(paper))
        )
        if not include_deleted:
            query = query.where(
                Sample.is_deleted.is_(False), MineralSite.is_deleted.is_(False)
            )
        if site_id is not None:
            query = query.where(Sample.mineral_site_id == site_id)
        if element is not None:
            query = query.where(
                self.element_filter(
                    element, include_bdl, SampleElement.sample_id == Sample.id
                )
            )
        with Session(self.engine, expire_on_commit=False) as session:
            total = session.execute(
                select(func.count()).select_from(query.subquery())
            ).scalar_one()
            page = query.order_by(Sample.mineral_site_id, Sample.public_id).offset(
                offset
            )
            if limit > 0:
                page = page.limit(limit)
            samples = list(session.execute(page).scalars())
        return samples, total

    def add_deposit(self, paper: Paper, site: MineralSiteAndInventory) -> None:
        """Add a geochem-hmi site to the paper."""
        with Session(self.engine, expire_on_commit=False) as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            self.check_new_deposit(session, paper, site)
            MineralSiteService(self.engine).fn__create(session, site)
            session.commit()

    def check_new_deposit(
        self, session: Session, paper: Paper, site: MineralSiteAndInventory
    ) -> None:
        """Refuse a new site when any site, removed or not, already has the
        paper's source_id and the same record_id, or the same site id (record
        ids that differ only in punctuation share one)."""
        taken = session.execute(
            select(MineralSite.site_id).where(
                or_(
                    (MineralSite.source_id == paper.source_id)
                    & (MineralSite.record_id == site.ms.record_id),
                    MineralSite.site_id == site.ms.site_id,
                )
            )
        ).first()
        if taken is not None:
            raise PaperConflictError(
                f"paper {paper.paper_id!r} already has a deposit with record_id "
                f"{site.ms.record_id!r}"
            )

    def move_samples(
        self,
        paper: Paper,
        sample_ids: list[InternalID],
        target_site_id: InternalID,
        user_uri: str,
    ) -> list[tuple[InternalID, InternalID]]:
        """Move samples to another site of the paper, all or none, in one
        transaction. A sample's id is derived from its site, so each moved
        sample is a copy under the target (a removed one there with the same
        sample_id is reused) and the original is marked removed. Returns
        (old id, new id) pairs in request order."""
        if not sample_ids:
            raise InvalidMoveError("sample_ids is empty")
        with Session(self.engine, expire_on_commit=False) as session:
            moved = self.fn__move_samples(
                session, paper, sample_ids, target_site_id, user_uri
            )
            session.commit()
        return moved

    def fn__move_samples(
        self,
        session: Session,
        paper: Paper,
        sample_ids: list[InternalID],
        target_site_id: InternalID,
        user_uri: str,
    ) -> list[tuple[InternalID, InternalID]]:
        """Move samples in `session`, without committing."""
        if len(set(sample_ids)) != len(sample_ids):
            raise InvalidMoveError("a sample is listed more than once")

        now = format_datetime(datetime.now(timezone.utc))
        now_ns = time.time_ns()
        target = session.execute(
            select(MineralSite).where(
                MineralSite.site_id == target_site_id, *self.paper_sites(paper)
            )
        ).scalar_one_or_none()
        if target is None:
            raise NotInPaperError(
                f"{target_site_id!r} is not a deposit of paper {paper.paper_id!r}"
            )
        if target.is_deleted:
            raise InvalidMoveError(f"deposit {target_site_id!r} is removed")

        found = {
            s.public_id: s
            for s in session.execute(
                select(Sample)
                .join(MineralSite, MineralSite.site_id == Sample.mineral_site_id)
                .where(Sample.public_id.in_(sample_ids), *self.paper_sites(paper))
            ).scalars()
        }
        missing = [i for i in sample_ids if i not in found]
        if missing:
            raise NotInPaperError(
                f"not samples of paper {paper.paper_id!r}: {', '.join(missing)}"
            )
        for i in sample_ids:
            if found[i].is_deleted:
                raise InvalidMoveError(f"sample {i!r} is removed")
            if found[i].mineral_site_id == target_site_id:
                raise InvalidMoveError(f"sample {i!r} is already on the target")

        new_ids = {
            i: make_sample_id(target_site_id, found[i].sample_id) for i in sample_ids
        }
        if len(set(new_ids.values())) != len(new_ids):
            raise PaperConflictError(
                "two of the samples have the same sample_id, so they would "
                "become one sample on the target"
            )
        existing = {
            s.public_id: s
            for s in session.execute(
                select(Sample).where(Sample.public_id.in_(list(new_ids.values())))
            ).scalars()
        }
        for i, new_id in new_ids.items():
            if new_id in existing and not existing[new_id].is_deleted:
                raise PaperConflictError(
                    f"deposit {target_site_id!r} already has a sample with "
                    f"sample_id {found[i].sample_id!r}"
                )

        moved, written, events = [], [], []
        for i in sample_ids:
            old = found[i]
            copy_data = {
                **old.to_dict(),
                "public_id": new_ids[i],
                "mineral_site_id": target_site_id,
                "is_deleted": False,
                "modified_at": now_ns,
            }
            for key in ("id", "deleted_by", "deleted_at"):
                copy_data.pop(key, None)
            copy = Sample.from_dict(copy_data)
            copy.edit_history = list(old.edit_history) + [
                EditEvent(
                    updated_by=user_uri,
                    updated_at=now,
                    changed_properties=[NS_GCO.uristr("has_sample")],
                )
            ]
            reused = existing.get(new_ids[i])
            if reused is not None:
                copy.id = reused.id
                session.execute(copy.get_update_query())
                events.append(EventLog.from_sample_update(copy))
            else:
                session.add(copy)
                session.flush()
                events.append(EventLog.from_sample_add(copy))

            old.is_deleted = True
            old.deleted_by = user_uri
            old.deleted_at = now
            old.modified_at = now_ns
            old.edit_history = list(old.edit_history) + [
                EditEvent(
                    updated_by=user_uri,
                    updated_at=now,
                    changed_properties=[NS_GCO.uristr("is_deleted")],
                )
            ]
            events.append(EventLog.from_sample_update(old))
            written += [copy, old]
            moved.append((i, new_ids[i]))

        session.flush()
        replace_sample_elements(session, written)
        session.add_all(events)
        return moved

    def fn__live_deposit(self, session: Session, paper: Paper, site_id: InternalID):
        """The paper's deposit `site_id` (id, source_id, record_id), refused
        when it isn't the paper's or is removed."""
        row = session.execute(
            select(
                MineralSite.id,
                MineralSite.source_id,
                MineralSite.record_id,
                MineralSite.is_deleted,
            ).where(MineralSite.site_id == site_id, *self.paper_sites(paper))
        ).one_or_none()
        if row is None:
            raise NotInPaperError(
                f"{site_id!r} is not a deposit of paper {paper.paper_id!r}"
            )
        if row.is_deleted:
            raise InvalidMoveError(f"deposit {site_id!r} is removed")
        return row

    def fn__leave_group(
        self, session: Session, site_id: InternalID, user_uri: str, moves: GroupMoves
    ) -> None:
        """Take a site out of its MinMod deposit group, with the sites sharing
        its source and record id, which always stay together."""
        source_id, record_id, old_group = session.execute(
            select(
                MineralSite.source_id, MineralSite.record_id, MineralSite.dedup_site_id
            ).where(MineralSite.site_id == site_id)
        ).one()
        group = session.execute(
            select(
                MineralSite.site_id, MineralSite.source_id, MineralSite.record_id
            ).where(MineralSite.dedup_site_id == old_group)
        ).all()
        stay = [
            r.site_id
            for r in group
            if (r.source_id, r.record_id) == (source_id, record_id)
        ]
        others = [r.site_id for r in group if r.site_id not in stay]
        if not others:
            moves.changed(old_group, None)
            return
        _, rest = MineralSiteService(self.engine).fn__update_same_as(
            session, user_uri, [stay, others]
        )
        moves.changed(old_group, rest)

    def fn__join_group(
        self,
        session: Session,
        site_id: InternalID,
        group: InternalID,
        user_uri: str,
        moves: GroupMoves,
    ) -> None:
        """Put a site, with the sites sharing its source and record id, in the
        MinMod deposit group `group` (an id from before this request)."""
        target = moves.resolve(group)
        if target is None:
            raise InvalidMoveError(
                f"{site_id!r} can't join MinMod deposit {group!r}: only deposits "
                "removed or split off here were in it"
            )
        current = session.execute(
            select(MineralSite.dedup_site_id).where(MineralSite.site_id == site_id)
        ).scalar_one()
        if current == target:
            return
        self.fn__leave_group(session, site_id, user_uri, moves)
        alone = session.execute(
            select(MineralSite.dedup_site_id).where(MineralSite.site_id == site_id)
        ).scalar_one()
        stay = list(
            session.execute(
                select(MineralSite.site_id).where(MineralSite.dedup_site_id == alone)
            ).scalars()
        )
        members = list(
            session.execute(
                select(MineralSite.site_id).where(MineralSite.dedup_site_id == target)
            ).scalars()
        )
        if not members:
            raise ArgumentError(f"MinMod deposit {group!r} is not found")
        (joined,) = MineralSiteService(self.engine).fn__update_same_as(
            session, user_uri, [members + stay]
        )
        moves.changed(target, joined)

    def fn__place(
        self,
        session: Session,
        paper: Paper,
        site: MineralSiteAndInventory,
        group: Optional[InternalID],
        user_uri: str,
        moves: GroupMoves,
    ) -> None:
        """Add a deposit to the paper, or bring back the removed one with its
        id, so a split or merge can be undone; then put it in `group` (an id
        from before this request), or in no group with other sites."""
        site_service = MineralSiteService(self.engine)
        rows = session.execute(
            select(
                MineralSite.id,
                MineralSite.site_id,
                MineralSite.is_deleted,
                MineralSite.created_by,
            ).where(
                or_(
                    (MineralSite.source_id == paper.source_id)
                    & (MineralSite.record_id == site.ms.record_id),
                    MineralSite.site_id == site.ms.site_id,
                )
            )
        ).all()
        if not rows:
            site.ms.dedup_site_id = ""
            if group is not None:
                target = moves.resolve(group)
                if target is None:
                    raise InvalidMoveError(
                        f"{site.ms.site_id!r} can't join MinMod deposit {group!r}: "
                        "only deposits removed or split off here were in it"
                    )
                site.ms.dedup_site_id = target
            site_service.fn__create(session, site)
            session.flush()
            return
        (row,) = rows if len(rows) == 1 else (None,)
        if (
            row is None
            or row.site_id != site.ms.site_id
            or not row.is_deleted
            or row.created_by != USER_URI
        ):
            raise PaperConflictError(
                f"paper {paper.paper_id!r} already has a deposit with record_id "
                f"{site.ms.record_id!r}"
            )
        site.ms.dedup_site_id = ""
        site.set_id(row.id)
        site_service.fn__update(session, site, edited_by=user_uri)
        # loaded objects still have it removed
        session.flush()
        session.expire_all()
        if group is None:
            self.fn__leave_group(session, site.ms.site_id, user_uri, moves)
        else:
            self.fn__join_group(session, site.ms.site_id, group, user_uri, moves)

    def split(
        self,
        paper: Paper,
        original: MineralSiteAndInventory,
        snapshot_id: Optional[int],
        parts: list[tuple[MineralSiteAndInventory, list[InternalID]]],
        user_uri: str,
    ) -> list[list[tuple[InternalID, InternalID]]]:
        """Split a deposit of the paper, all or none, in one transaction.
        `original` is the deposit as it should be afterwards (removed when
        is_deleted, and then every live sample must go to a part). It leaves
        its MinMod deposit group unless its dedup_site_uri names the group to
        be in; a removed one always leaves. Each part is added, or brought back
        if it was removed, in the group its dedup_site_uri names, and its
        samples are moved to it. Group ids are those from before the split.
        Returns the (old id, new id) pairs per part."""
        site_id = original.ms.site_id
        if not parts:
            raise InvalidMoveError("new is empty")
        part_ids = [p.ms.site_id for p, _ in parts]
        if site_id in part_ids or len(set(part_ids)) != len(part_ids):
            raise PaperConflictError("the new deposits need distinct record ids")
        requested = [i for _, ids in parts for i in ids]
        if len(set(requested)) != len(requested):
            raise InvalidMoveError("a sample is listed more than once")
        group = requested_group(original)
        part_groups = [requested_group(p) for p, _ in parts]

        site_service = MineralSiteService(self.engine)
        with Session(self.engine, expire_on_commit=False) as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            current = self.fn__live_deposit(session, paper, site_id)

            on_site = dict(
                session.execute(
                    select(Sample.public_id, Sample.is_deleted).where(
                        Sample.mineral_site_id == site_id
                    )
                ).all()
            )
            missing = [i for i in requested if i not in on_site]
            if missing:
                raise NotInPaperError(
                    f"not samples of deposit {site_id!r}: {', '.join(missing)}"
                )
            if original.ms.is_deleted:
                left = sorted(
                    i
                    for i, removed in on_site.items()
                    if not removed and i not in requested
                )
                if left:
                    raise InvalidMoveError(
                        f"deposit {site_id!r} is removed, so each of its samples "
                        f"must go to a new deposit; not assigned: {', '.join(left)}"
                    )

            moves = GroupMoves()
            if group is None or original.ms.is_deleted:
                self.fn__leave_group(session, site_id, user_uri, moves)
            else:
                self.fn__join_group(session, site_id, group, user_uri, moves)
            original.set_id(current.id)
            site_service.fn__update(session, original, snapshot_id, edited_by=user_uri)

            moved = []
            for (part, sample_ids), part_group in zip(parts, part_groups):
                self.fn__place(session, paper, part, part_group, user_uri, moves)
                moved.append(
                    self.fn__move_samples(
                        session, paper, sample_ids, part.ms.site_id, user_uri
                    )
                    if sample_ids
                    else []
                )
            session.commit()
        return moved

    def merge(
        self,
        paper: Paper,
        target_id: InternalID,
        target: Optional[MineralSiteAndInventory],
        create: bool,
        snapshot_id: Optional[int],
        removed: list[tuple[MineralSiteAndInventory, int]],
        user_uri: str,
    ) -> list[tuple[InternalID, InternalID]]:
        """Merge deposits of the paper into `target_id`, all or none, in one
        transaction. With `create` the target is the site `target`, added or
        brought back if it was removed; otherwise it is an existing deposit,
        updated from `target` unless that is None. `removed` are the other
        deposits as they should be afterwards (removed), each with its
        snapshot id: their live samples move to the target and they leave
        their MinMod deposit groups. The target goes in the group its
        dedup_site_uri names (an id from before the merge); without one an
        existing target stays where it is and a new one is in no group.
        Returns the (old id, new id) pairs of the moved samples."""
        removed_ids = [r.ms.site_id for r, _ in removed]
        if not removed_ids:
            raise InvalidMoveError("there is nothing to merge into the target")
        if target_id in removed_ids or len(set(removed_ids)) != len(removed_ids):
            raise InvalidMoveError("a deposit is listed more than once")
        group = requested_group(target) if target is not None else None

        site_service = MineralSiteService(self.engine)
        with Session(self.engine, expire_on_commit=False) as session:
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            if not create:
                target_row = self.fn__live_deposit(session, paper, target_id)
            rows = [self.fn__live_deposit(session, paper, i) for i in removed_ids]

            sample_ids = []
            for i in removed_ids:
                sample_ids += session.execute(
                    select(Sample.public_id)
                    .where(Sample.mineral_site_id == i, Sample.is_deleted.is_(False))
                    .order_by(Sample.public_id)
                ).scalars()

            moves = GroupMoves()
            for i in removed_ids:
                self.fn__leave_group(session, i, user_uri, moves)
            if create:
                assert target is not None
                self.fn__place(session, paper, target, group, user_uri, moves)
            elif target is not None:
                target.set_id(target_row.id)
                site_service.fn__update(
                    session, target, snapshot_id, edited_by=user_uri
                )
                if group is not None:
                    self.fn__join_group(session, target_id, group, user_uri, moves)

            moved = (
                self.fn__move_samples(session, paper, sample_ids, target_id, user_uri)
                if sample_ids
                else []
            )
            for (site, snapshot), row in zip(removed, rows):
                site.set_id(row.id)
                site_service.fn__update(session, site, snapshot, edited_by=user_uri)
            session.commit()
        return moved

    def get_jsonld(self, paper: Paper, jsonld_dir: Path) -> str:
        """The paper's JSON-LD as MinMod has it now: its file plus the edits
        not yet written back to it."""
        # events before the file: an edit written back in between is then in
        # both, and applying it again changes nothing
        with Session(self.engine) as session:
            events = (
                session.execute(
                    select(EventLog)
                    .where(EventLog.geochem_synced.is_(False))
                    .order_by(EventLog.id)
                )
                .scalars()
                .all()
            )
        journal = GeoChemJournal()
        journal.handle(events)

        path = jsonld_dir / paper.file
        if paper.paper_id not in journal.journal:
            return path.read_text()
        doc = read_paper_file(path)
        journal.apply(paper.paper_id, doc)
        return dump_paper(doc)

    def register(
        self,
        doc: dict,
        registered_by: str,
        jsonld_dir: Path,
        entity_dir: Optional[Path] = None,
    ) -> Registration:
        """Add a GeoChem paper from its canonical JSON-LD, unless MinMod has it
        already: then nothing is changed, so edits made since are kept. Either
        way the ids MinMod uses for its sites and samples come back."""
        # imported here: the loader builds on the services this module uses
        from minmodkg.etl.geochem_loader import load_paper

        paper_id = clean(doc.get("paper_id"))
        if not isinstance(paper_id, str) or not PAPER_ID.match(paper_id):
            raise ValueError(
                "paper_id is required: letters, digits, '.', '_' or '-' only"
            )
        source_id = paper_source_id(doc)
        if source_id is None:
            raise ValueError("paper_doi is required")

        with Session(self.engine, expire_on_commit=False) as session:
            same_id = session.get(Paper, paper_id)
            same_doi = session.execute(
                select(Paper).where(Paper.source_id == source_id)
            ).scalar_one_or_none()
        if same_doi is not None and same_doi.paper_id != paper_id:
            raise PaperConflictError(
                f"DOI {doc['paper_doi']!r} is already registered as paper "
                f"{same_doi.paper_id!r}"
            )
        if same_id is not None:
            if same_id.source_id != source_id:
                raise PaperConflictError(
                    f"paper {paper_id!r} is already registered with DOI {same_id.doi!r}"
                )
            return Registration(False, same_id, *self.id_mapping(doc))

        # a site id taken by another owner means someone published this paper's
        # deposits outside it; loading would collide with them
        site_ids = [site_id for site_id, _ in deposit_sites(doc)]
        with Session(self.engine) as session:
            taken = session.execute(
                select(MineralSite.site_id, MineralSite.created_by).where(
                    MineralSite.site_id.in_(site_ids),
                    MineralSite.created_by != USER_URI,
                )
            ).first()
        if taken is not None:
            raise PaperConflictError(
                f"site {taken[0]!r} already exists, owned by {taken[1]!r}, "
                "outside this paper; resolve it before registering the paper"
            )

        file = f"geochem_{paper_id}.canonical.jsonld"
        path = jsonld_dir / file
        if path.exists():
            raise PaperConflictError(
                f"{file} is already in the JSON-LD directory but not loaded; "
                "load it with the GeoChem loader"
            )
        write_paper_file(path, doc)
        try:
            load_paper(doc, file, EntityResolver.build(entity_dir), False, 50000)
        except Exception:
            # keep the file only if the paper made it into the database, so a
            # failed triple-store load can be finished with the loader
            if self.find_by_id(paper_id) is None:
                path.unlink(missing_ok=True)
            raise

        with Session(self.engine, expire_on_commit=False) as session:
            paper = session.get(Paper, paper_id)
            assert paper is not None
            paper.registered_by = registered_by
            session.commit()
        return Registration(True, paper, *self.id_mapping(doc))

    def id_mapping(self, doc: dict) -> tuple[list[dict], list[dict]]:
        """The site and sample ids MinMod derives for each deposit and sample
        node of the document, and whether MinMod has them."""
        sites, samples = [], []
        seen: set[tuple[str, str]] = set()
        deposits = doc.get("deposits") or []
        for (site_id, deposit), record_id in zip(
            deposit_sites(doc), deposit_record_ids(deposits)
        ):
            sites.append(
                {"node_id": node_id(deposit), "record_id": record_id, "id": site_id}
            )
            for node in deposit.get("samples") or []:
                key = sample_key(node)
                # a sample split across nodes shares one @id; list it once
                if key is not None and (site_id, key) not in seen:
                    seen.add((site_id, key))
                    samples.append(
                        {
                            "node_id": node_id(node),
                            "sample_id": key,
                            "mineral_site_id": site_id,
                            "id": make_sample_id(site_id, key),
                        }
                    )

        with Session(self.engine) as session:
            known_sites = set(
                session.execute(
                    select(MineralSite.site_id).where(
                        MineralSite.site_id.in_([x["id"] for x in sites])
                    )
                ).scalars()
            )
            known_samples = set(
                session.execute(
                    select(Sample.public_id).where(
                        Sample.public_id.in_({x["id"] for x in samples})
                    )
                ).scalars()
            )
        for x in sites:
            x["in_minmod"] = x["id"] in known_sites
        for x in samples:
            x["in_minmod"] = x["id"] in known_samples
        return sites, samples
