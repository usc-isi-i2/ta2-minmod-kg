from __future__ import annotations

import hashlib
import re
from typing import Annotated, Optional

from fastapi import (
    APIRouter,
    Body,
    Header,
    HTTPException,
    Query,
    Response,
    status,
)
from minmodkg.api.dependencies import (
    CurrentUserDep,
    PaperServiceDep,
    norm_commodity,
    norm_country_or_alias,
    norm_deposit_type,
    norm_element,
    norm_state_or_province,
)
from minmodkg.api.models.public_mineral_site import (
    InputPublicMineralSite,
    OutputPublicMineralSite,
)
from minmodkg.api.models.public_sample import OutputPublicSample
from minmodkg.api.routers.mineral_site import _validate_site
from minmodkg.models.kg.reference import Document, Reference
from minmodkg.models.kgrel.mineral_site import MineralSiteAndInventory
from minmodkg.models.kgrel.paper import GEOCHEM_USER_URI, Paper
from minmodkg.config import GEOCHEM_ENTITY_DIR, GEOCHEM_JSONLD_DIR
from minmodkg.services.mineral_site import (
    ArgumentError,
    ExpiredSnapshotIdError,
    MineralSiteService,
)
from minmodkg.services.paper import (
    InvalidMoveError,
    NotInPaperError,
    PaperConflictError,
    PaperService,
)
from minmodkg.typing import InternalID
from pydantic import BaseModel, TypeAdapter, ValidationError
from slugify import slugify

router = APIRouter(tags=["papers"])

ElementQuery = Annotated[
    Optional[str],
    Query(
        description="An element measured in the samples: symbol or name, e.g. Ga or Gallium."
    ),
]
IncludeBdlQuery = Annotated[
    bool,
    Query(
        description="Also match readings below the detection limit. Needs `element`."
    ),
]
IncludeDeletedQuery = Annotated[
    bool,
    Query(description="Also return removed deposits, samples, analyses and elements."),
]
# a deposit's record_id becomes part of its JSON-LD @id
RECORD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$")


class MoveSamples(BaseModel):
    sample_ids: list[InternalID]
    target_site_id: InternalID


class SplitDeposit(BaseModel):
    keep: Optional[dict] = None
    new: list[dict]


class MergeDeposits(BaseModel):
    site_ids: list[InternalID]
    target: Optional[InternalID] = None
    site: Optional[dict] = None


def paper_dict(paper: Paper, modified_at: int) -> dict:
    """The paper as the API returns it; `modified_at` is when it last changed,
    see PaperService.last_modified."""
    d = paper.to_dict()
    d.pop("file", None)
    d["modified_at"] = modified_at
    return d


def norm_element_filter(element: Optional[str], include_bdl: bool) -> Optional[str]:
    if element is None:
        if include_bdl:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="include_bdl needs element",
            )
        return None
    return norm_element(element)


def without_removed(sample: dict) -> dict:
    """The sample without its removed analyses and elements."""
    analyses = []
    for analysis in sample.get("analyses") or []:
        if analysis.get("is_deleted"):
            continue
        elements = [
            e for e in analysis.get("elements") or [] if not e.get("is_deleted")
        ]
        analyses.append({**analysis, "elements": elements})
    return {**sample, "analyses": analyses}


def get_paper_or_404(paper_service: PaperService, paper_id: str) -> Paper:
    paper = paper_service.find_by_id(paper_id)
    if paper is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The requested paper does not exist.",
        )
    return paper


@router.get("/papers")
def list_papers(
    paper_service: PaperServiceDep,
    commodity: Optional[str] = None,
    element: ElementQuery = None,
    include_bdl: IncludeBdlQuery = False,
    deposit_type: Optional[str] = None,
    country: Optional[str] = None,
    state_or_province: Optional[str] = None,
    dedup_site_id: Optional[InternalID] = None,
    site_id: Optional[InternalID] = None,
    limit: Annotated[int, Query(ge=0)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    return_count: Annotated[bool, Query()] = False,
):
    """Search papers: those with a site matching every filter, each with its
    matching sites. Entity filters take a name or a MinMod id; country also
    an ISO alpha-2/alpha-3 code."""
    results, total = paper_service.find_papers(
        commodity=norm_commodity(commodity) if commodity is not None else None,
        element=norm_element_filter(element, include_bdl),
        include_bdl=include_bdl,
        deposit_type=(
            norm_deposit_type(deposit_type) if deposit_type is not None else None
        ),
        country=norm_country_or_alias(country) if country is not None else None,
        state_or_province=(
            norm_state_or_province(state_or_province)
            if state_or_province is not None
            else None
        ),
        dedup_site_id=dedup_site_id,
        site_id=site_id,
        limit=limit,
        offset=offset,
        return_count=return_count,
    )
    modified = paper_service.last_modified([paper for paper, _ in results])
    items = [
        {
            **paper_dict(paper, modified[paper.paper_id]),
            "sites": [
                {
                    "id": site.site_id,
                    "record_id": site.record_id,
                    "name": site.name,
                    "dedup_site_id": site.dedup_site_id,
                }
                for site in sites
            ],
        }
        for paper, sites in results
    ]
    if return_count:
        return {"items": items, "total": total}
    return items


@router.post("/papers")
def register_paper(
    doc: Annotated[dict, Body()],
    paper_service: PaperServiceDep,
    user: CurrentUserDep,
    response: Response,
):
    """Register a GeoChem paper from its canonical JSON-LD. Call it on every
    upload: a new paper is added to MinMod; one MinMod already has is left
    exactly as it is. Returns the site and sample ids to use from then on."""
    if GEOCHEM_JSONLD_DIR is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This server is not configured to register GeoChem papers.",
        )
    try:
        reg = paper_service.register(
            doc, user.get_uri(), GEOCHEM_JSONLD_DIR, GEOCHEM_ENTITY_DIR
        )
    except PaperConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    response.status_code = (
        status.HTTP_201_CREATED if reg.created else status.HTTP_200_OK
    )
    return {
        "created": reg.created,
        "message": (
            "The paper was added to MinMod."
            if reg.created
            else "This paper already exists in MinMod; nothing was changed. "
            "Use the ids below."
        ),
        "paper": paper_dict(
            reg.paper, paper_service.last_modified([reg.paper])[reg.paper.paper_id]
        ),
        "sites": reg.sites,
        "samples": reg.samples,
    }


@router.get("/papers/{paper_id}")
def get_paper(
    paper_id: str,
    paper_service: PaperServiceDep,
    element: ElementQuery = None,
    include_bdl: IncludeBdlQuery = False,
    include_deleted: IncludeDeletedQuery = False,
):
    element = norm_element_filter(element, include_bdl)
    paper = get_paper_or_404(paper_service, paper_id)
    modified = paper_service.last_modified([paper])
    return {
        **paper_dict(paper, modified[paper_id]),
        "sites": [
            {
                **OutputPublicMineralSite.from_kgrel(site).to_dict(),
                "sample_count": count,
            }
            for site, count in paper_service.get_sites(
                paper, element, include_bdl, include_deleted
            )
        ],
    }


@router.get("/papers/{paper_id}/samples")
def get_paper_samples(
    paper_id: str,
    paper_service: PaperServiceDep,
    site_id: Optional[InternalID] = None,
    element: ElementQuery = None,
    include_bdl: IncludeBdlQuery = False,
    limit: Annotated[int, Query(ge=0)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    include_deleted: IncludeDeletedQuery = False,
):
    element = norm_element_filter(element, include_bdl)
    paper = get_paper_or_404(paper_service, paper_id)
    samples, total = paper_service.find_samples(
        paper,
        site_id=site_id,
        element=element,
        include_bdl=include_bdl,
        limit=limit,
        offset=offset,
        include_deleted=include_deleted,
    )
    items = [OutputPublicSample.from_kgrel(s).to_dict() for s in samples]
    if not include_deleted:
        items = [without_removed(item) for item in items]
    return {"total": total, "items": items}


def paper_site(
    paper: Paper, body: dict, user_uri: str, record_id: Optional[str] = None
) -> MineralSiteAndInventory:
    """A geochem-hmi site of the paper from a request body shaped as for PUT
    /mineral-sites/{id}; source_id and the owner come from the paper, and
    record_id, unless given, from the body or the slug of `name`."""
    record_id = record_id or body.get("record_id")
    if not record_id and isinstance(body.get("name"), str):
        record_id = slugify(body["name"])
    if not isinstance(record_id, str) or not RECORD_ID.match(record_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="record_id (or name) is required: letters, digits, '.', '_' or '-'",
        )
    data = {
        **body,
        "source_id": paper.source_id,
        "record_id": record_id,
        "created_by": GEOCHEM_USER_URI,
    }
    if not data.get("reference"):
        document = Document(doi=paper.doi, uri=paper.source_id, title=paper.title)
        data["reference"] = [Reference(document=document).to_dict()]
    try:
        site = TypeAdapter(InputPublicMineralSite).validate_python(data)
    except ValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e)
        )
    _validate_site(site, one_document=True)
    return site.to_kgrel(GEOCHEM_USER_URI, editor_uri=user_uri)


def paper_deposit_or_404(
    paper_service: PaperService, paper: Paper, site_id: InternalID
) -> MineralSiteAndInventory:
    site = MineralSiteService(paper_service.engine).find_by_id(site_id)
    if (
        site is None
        or site.ms.source_id != paper.source_id
        or site.ms.created_by != GEOCHEM_USER_URI
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{site_id!r} is not a deposit of paper {paper.paper_id!r}",
        )
    return site


def removed_version(
    paper: Paper, site: MineralSiteAndInventory, user_uri: str
) -> MineralSiteAndInventory:
    """The deposit as it is now, marked removed."""
    body = {**site.ms.to_kg().to_dict(), "is_deleted": True}
    return paper_site(paper, body, user_uri, site.ms.record_id)


@router.post("/papers/{paper_id}/deposits", status_code=status.HTTP_201_CREATED)
def add_deposit(
    paper_id: str,
    body: Annotated[dict, Body()],
    paper_service: PaperServiceDep,
    user: CurrentUserDep,
):
    """Add a deposit to the paper. The body is a mineral site as for
    PUT /mineral-sites/{id}; source_id and the owner come from the paper.
    record_id defaults to the slug of `name`."""
    paper = get_paper_or_404(paper_service, paper_id)
    new_site = paper_site(paper, body, user.get_uri())
    try:
        paper_service.add_deposit(paper, new_site)
    except PaperConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ArgumentError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return OutputPublicMineralSite.from_kgrel(new_site).to_dict()


@router.post("/papers/{paper_id}/deposits/merge")
def merge_deposits(
    paper_id: str,
    body: MergeDeposits,
    paper_service: PaperServiceDep,
    user: CurrentUserDep,
    snapshot_id: Annotated[Optional[int], Query()] = None,
):
    """Merge deposits of the paper into one, all or none; a split undoes it.
    With `target`, one of `site_ids` is kept and, when `site` is given,
    updated from it as PUT /mineral-sites/{id} would; without it, a deposit
    is added from `site`, or brought back if it was removed. The other
    deposits are removed, their samples are moved to the target and they
    leave their MinMod deposit groups. The target goes in the group its
    dedup_site_uri names (an id from before the merge); without one, a kept
    target stays where it is. `snapshot_id` is the kept target's."""
    paper = get_paper_or_404(paper_service, paper_id)
    if len(set(body.site_ids)) != len(body.site_ids):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="a deposit is listed more than once",
        )
    if body.target is not None and body.target not in body.site_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target must be one of site_ids",
        )
    if body.target is None and body.site is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="site is required when there is no target",
        )
    current = {i: paper_deposit_or_404(paper_service, paper, i) for i in body.site_ids}

    target = None
    if body.target is not None:
        target_id = body.target
        if body.site is not None:
            record_id = current[target_id].ms.record_id
            target = paper_site(paper, body.site, user.get_uri(), record_id)
    else:
        assert body.site is not None
        target = paper_site(paper, body.site, user.get_uri())
        target_id = target.ms.site_id
    removed = [
        (removed_version(paper, site, user.get_uri()), site.ms.modified_at)
        for i, site in current.items()
        if i != target_id
    ]

    try:
        moved = paper_service.merge(
            paper,
            target_id,
            target,
            body.target is None,
            snapshot_id,
            removed,
            user.get_uri(),
        )
    except NotInPaperError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except (PaperConflictError, ExpiredSnapshotIdError) as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except (InvalidMoveError, ArgumentError) as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {
        "id": target_id,
        "removed": [site.ms.site_id for site, _ in removed],
        "moved": [{"from": old, "to": new} for old, new in moved],
    }


@router.post("/papers/{paper_id}/deposits/{site_id}/split")
def split_deposit(
    paper_id: str,
    site_id: InternalID,
    body: SplitDeposit,
    paper_service: PaperServiceDep,
    user: CurrentUserDep,
    snapshot_id: Annotated[Optional[int], Query()] = None,
):
    """Split a deposit of the paper, all or none; a merge undoes it. `keep`
    updates the original as PUT /mineral-sites/{id} would; without it the
    original is removed and each of its samples must go to a part. Each part
    in `new` is added, or brought back if it was removed, and its
    `sample_ids` are moved to it. The original leaves its MinMod deposit
    group unless `keep` has a dedup_site_uri; it and each part go in the
    group their dedup_site_uri names (an id from before the split)."""
    paper = get_paper_or_404(paper_service, paper_id)
    current = paper_deposit_or_404(paper_service, paper, site_id)
    if body.keep is not None:
        original = paper_site(paper, body.keep, user.get_uri(), current.ms.record_id)
    else:
        original = removed_version(paper, current, user.get_uri())
        snapshot_id = current.ms.modified_at
    parts = []
    for part in body.new:
        sample_ids = part.get("sample_ids") or []
        if not isinstance(sample_ids, list):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="sample_ids must be a list",
            )
        site = {k: v for k, v in part.items() if k != "sample_ids"}
        parts.append((paper_site(paper, site, user.get_uri()), sample_ids))

    try:
        moved = paper_service.split(paper, original, snapshot_id, parts, user.get_uri())
    except NotInPaperError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except (PaperConflictError, ExpiredSnapshotIdError) as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except (InvalidMoveError, ArgumentError) as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {
        "kept": None if original.ms.is_deleted else site_id,
        "removed": site_id if original.ms.is_deleted else None,
        "new": [
            {
                "id": site.ms.site_id,
                "moved": [{"from": old, "to": new} for old, new in pairs],
            }
            for (site, _), pairs in zip(parts, moved)
        ],
    }


@router.post("/papers/{paper_id}/samples/move")
def move_samples(
    paper_id: str,
    body: MoveSamples,
    paper_service: PaperServiceDep,
    user: CurrentUserDep,
):
    """Move samples to another deposit of the paper, all or none. Each moved
    sample gets a new id (it is derived from the deposit); the old record
    stays, marked removed."""
    paper = get_paper_or_404(paper_service, paper_id)
    try:
        moved = paper_service.move_samples(
            paper, body.sample_ids, body.target_site_id, user.get_uri()
        )
    except NotInPaperError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PaperConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except InvalidMoveError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"moved": [{"from": old, "to": new} for old, new in moved]}


@router.get("/papers/{paper_id}/jsonld")
def get_paper_jsonld(
    paper_id: str,
    paper_service: PaperServiceDep,
    if_none_match: Annotated[Optional[str], Header()] = None,
):
    """The paper's canonical JSON-LD, with every edit published so far."""
    if GEOCHEM_JSONLD_DIR is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="This server is not configured to serve GeoChem papers.",
        )
    paper = get_paper_or_404(paper_service, paper_id)
    try:
        body = paper_service.get_jsonld(paper, GEOCHEM_JSONLD_DIR).encode()
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"The JSON-LD file of paper {paper_id!r} is missing.",
        )

    etag = f'"{hashlib.sha256(body).hexdigest()[:32]}"'
    if if_none_match is not None and etag in if_none_match:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED, headers={"ETag": etag}
        )
    return Response(
        content=body, media_type="application/ld+json", headers={"ETag": etag}
    )
