"""Add a drop's GeoChem papers to the dev stack, replacing older copies.

python -m minmodkg.etl.geochem_ingest <drop_dir> --env-file deploy/geochem-dev/.env

Unlike the refresh, nothing else is touched: each paper in the drop replaces
the paper with the same paper_id, or is added. A paper whose JSON-LD is
byte-identical to the loaded one is left as it is, unless named with
--reload (to attach a PDF or supplement found since). Held back, and reported:
- a paper changed on dev since it was delivered (its file no longer matches
  the digest recorded then; for papers delivered before digests were kept,
  its JSON-LD has an edit_history), since loading it would lose the
  changes, unless named with --replace-edited
- a paper whose DOI another paper already has
- a paper with no paper_id, which the loader can't load on its own
With --strict, a drop with anything held back or excluded, or a paper
without its extraction workbook, is not loaded at all and the command exits
3, so an unattended run leaves it for someone to look at.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Optional

import typer
from minmodkg.etl.geochem_drop import Drop, clean
from minmodkg.etl.geochem_refresh import (
    COMPOSE_FILE,
    QUERIES,
    SERVICES,
    Stack,
    back_up,
    check,
    digest,
    finish,
    load_hmi,
    read_delivered,
    record_delivered,
    run_loader,
    unpack_supplements,
)

NEEDS_REVIEW = 3

app = typer.Typer(pretty_exceptions_short=True, pretty_exceptions_enable=False)


def has_edits(value: Any) -> bool:
    if isinstance(value, dict):
        if value.get("edit_history"):
            return True
        return any(has_edits(v) for v in value.values())
    if isinstance(value, list):
        return any(has_edits(v) for v in value)
    return False


@dataclass
class Plan:
    # drop paper id -> the paper_id the loader knows it by
    loader_ids: dict[str, str] = field(default_factory=dict)
    # drop paper id -> where its JSON-LD goes in the JSON-LD dir
    targets: dict[str, Path] = field(default_factory=dict)
    replaced: list[str] = field(default_factory=list)
    # identical to the loaded copy, loaded again because --reload names them
    reloaded: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    held: dict[str, str] = field(default_factory=dict)


def plan(
    drop: Drop,
    jsonld_dir: Path,
    replace_edited: frozenset[str],
    reload: frozenset[str] = frozenset(),
) -> Plan:
    """Match the drop's papers to the ones already loaded."""
    loaded: dict[str, tuple[Path, dict]] = {}
    doi_owner: dict[str, str] = {}
    for path in sorted(jsonld_dir.rglob("*.jsonld")) if jsonld_dir.exists() else []:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if paper_id := clean(doc.get("paper_id")):
            loaded[paper_id] = (path, doc)
            if doi := clean(doc.get("paper_doi")):
                doi_owner[doi] = paper_id
    taken = {path: paper_id for paper_id, (path, _) in loaded.items()}
    delivered = read_delivered(jsonld_dir)

    out = Plan()
    for b in drop.bundles:
        doc = json.loads(b.jsonld.read_text(encoding="utf-8"))
        paper_id = clean(doc.get("paper_id"))
        if paper_id is None:
            out.held[b.paper_id] = "no paper_id in the JSON-LD"
            continue
        owner = doi_owner.get(b.doi) if b.doi else None
        if owner and owner != paper_id:
            out.held[b.paper_id] = f"DOI {b.doi} is already loaded as {owner}"
            continue
        if paper_id in loaded:
            path, old = loaded[paper_id]
            same = path.read_bytes() == b.jsonld.read_bytes()
            if same and paper_id not in reload:
                out.unchanged.append(b.paper_id)
                continue
            key = path.relative_to(jsonld_dir).as_posix()
            changed = (
                digest(path) != delivered[key] if key in delivered else has_edits(old)
            )
            if changed and paper_id not in replace_edited:
                out.held[b.paper_id] = (
                    "changed on dev since it was delivered; pass "
                    f"--replace-edited {paper_id} to overwrite the changes"
                )
                continue
            (out.reloaded if same else out.replaced).append(b.paper_id)
        else:
            path = jsonld_dir / b.jsonld.name
            if path in taken:
                out.held[b.paper_id] = f"{path.name} already holds {taken[path]}"
                continue
        out.loader_ids[b.paper_id] = paper_id
        out.targets[b.paper_id] = path
    return out


def needs_review(drop: Drop, p: Plan) -> list[str]:
    reasons = [f"{paper_id}: {why}" for paper_id, why in p.held.items()]
    reasons += [f"{paper_id}: {why}" for paper_id, why in drop.excluded.items()]
    reasons += [
        f"{b.paper_id}: no extraction workbook" for b in drop.bundles if not b.workbook
    ]
    return reasons


@app.command()
def main(
    drop_dir: Annotated[Path, typer.Argument(help="New extraction drop")],
    env_file: Annotated[
        Path, typer.Option(help="The dev stack's .env")
    ] = COMPOSE_FILE.parent / ".env",
    exclude: Annotated[
        Optional[list[str]], typer.Option(help="Paper ids to leave out")
    ] = None,
    replace_edited: Annotated[
        Optional[list[str]],
        typer.Option(help="Paper ids to load even though edited on dev"),
    ] = None,
    reload: Annotated[
        Optional[list[str]],
        typer.Option(help="Paper ids to load again even though unchanged"),
    ] = None,
    backup_root: Annotated[
        Path, typer.Option(help="Each run backs up into a dated dir here")
    ] = Path("~/geochem-refresh-backups").expanduser(),
    check_only: Annotated[
        bool, typer.Option(help="Only report what would be loaded")
    ] = False,
    strict: Annotated[
        bool, typer.Option(help="Load nothing, exit 3, if anything needs a look")
    ] = False,
    catalog: Annotated[
        bool, typer.Option(help="Look PDFs and supplements up on the doc server")
    ] = True,
    catalog_index: Annotated[
        Optional[Path],
        typer.Option(help="The doc server's saved catalog, to read files in place"),
    ] = None,
    journals_dir: Annotated[
        Optional[Path],
        typer.Option(help="The doc server's journals dir, with --catalog-index"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask to confirm")] = False,
):
    if (catalog_index is None) != (journals_dir is None):
        raise typer.BadParameter("pass --catalog-index and --journals-dir together")
    local = (catalog_index, journals_dir) if catalog_index and journals_dir else None
    backup_dir = backup_root / datetime.now().strftime("%Y-%m-%d_%H%M%S")
    stack = Stack(env_file)
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) if check_only else backup_dir / "catalog"
        drop = check(drop_dir, exclude, env_file, catalog, cache, local)
        p = plan(
            drop,
            stack.jsonld_dir,
            frozenset(replace_edited or []),
            frozenset(reload or []),
        )
        for paper_id in sorted(set(reload or []) - {b.paper_id for b in drop.bundles}):
            typer.secho(f"  --reload {paper_id}: not in the drop", fg="yellow")
        drop.bundles = [b for b in drop.bundles if b.paper_id in p.targets]
        n_new = len(p.targets) - len(p.replaced) - len(p.reloaded)
        reloaded = f", {len(p.reloaded)} reloaded" if p.reloaded else ""
        typer.echo(
            f"Against the loaded papers: {n_new} new, {len(p.replaced)} replace "
            f"older copies{reloaded}, {len(p.unchanged)} unchanged, "
            f"{len(p.held)} held back"
        )
        for paper_id, why in p.held.items():
            typer.secho(f"  held back {paper_id}: {why}", fg="yellow")
        if check_only:
            return

    if strict and (reasons := needs_review(drop, p)):
        typer.secho(f"Not loading {drop_dir}; it needs a look:", fg="red")
        for reason in reasons:
            typer.echo(f"  {reason}")
        raise typer.Exit(NEEDS_REVIEW)
    if not drop.bundles:
        typer.echo("Nothing to load")
        return
    if not yes:
        typer.confirm(
            f"Load {len(drop.bundles)} papers into the GeoChem dev stack?", abort=True
        )

    stack.compose("stop", *SERVICES)
    try:
        pending = int(
            stack.psql("minmod", (QUERIES / "geochem_pending_edits.sql").read_text())[
                0
            ][0]
        )
        if pending:
            typer.secho(
                f"{pending} edits are not written back to the JSON-LD yet; "
                "try again once the GeoChem sync has caught up",
                fg="red",
            )
            raise typer.Exit(1)
        back_up(stack, backup_dir)
        if stack.jsonld_dir.exists():
            shutil.copytree(stack.jsonld_dir, backup_dir / "geochem-jsonld")

        for b in drop.bundles:
            target = p.targets[b.paper_id]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(b.jsonld, target)
        record_delivered(
            stack.jsonld_dir, [p.targets[b.paper_id] for b in drop.bundles]
        )
        typer.echo("Loading MinMod")
        with_doi = sorted({p.loader_ids[b.paper_id] for b in drop.bundles if b.doi})
        if with_doi:
            run_loader(stack, *(arg for i in with_doi for arg in ("--paper", i)))
            stack.fuseki_compact()

        typer.echo("Loading the HMI")
        unpack_supplements(drop, backup_dir / "supplements")
        failed = load_hmi(stack, drop, wipe=False)
    finally:
        stack.compose("up", "-d", *SERVICES)
    finish(
        stack,
        drop,
        drop_dir,
        backup_dir,
        failed,
        {
            "held": p.held,
            "replaced": p.replaced,
            "reloaded": p.reloaded,
            "unchanged": p.unchanged,
        },
    )


if __name__ == "__main__":
    app()
