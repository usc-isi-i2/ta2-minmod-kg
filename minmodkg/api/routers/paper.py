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
from minmodkg.models.kgrel.paper import GEOCHEM_USER_URI, Paper
from minmodkg.config import GEOCHEM_ENTITY_DIR, GEOCHEM_JSONLD_DIR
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
    record_id = body.get("record_id")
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
    new_site = site.to_kgrel(GEOCHEM_USER_URI, editor_uri=user.get_uri())
    try:
        paper_service.add_deposit(paper, new_site)
    except PaperConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    return OutputPublicMineralSite.from_kgrel(new_site).to_dict()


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
