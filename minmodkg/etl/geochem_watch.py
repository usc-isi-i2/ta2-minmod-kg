"""Watch a folder for GeoChem drops and ingest each one as it arrives.

python -m minmodkg.etl.geochem_watch <root> --env-file deploy/geochem-dev/.env

A drop is a folder put in <root>/inbox. It is picked up once it holds a
READY file, so one still being copied is left alone. It moves to
<root>/processing while it loads, then to processed/, held/ (nothing was
loaded: something needs a look) or failed/, named <time>_<drop>, with the
ingest's output in log.txt. To retry a held or failed drop, fix it and move
it back into the inbox, or run the ingest on it by hand.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Optional

import typer
from minmodkg.etl.geochem_ingest import NEEDS_REVIEW
from minmodkg.etl.geochem_refresh import COMPOSE_FILE

READY = "READY"
STATES = ("inbox", "processing", "processed", "held", "failed")

app = typer.Typer(pretty_exceptions_short=True, pretty_exceptions_enable=False)


def ready_drops(root: Path) -> list[Path]:
    drops = [d for d in (root / "inbox").iterdir() if (d / READY).is_file()]
    return sorted(drops, key=lambda d: (d / READY).stat().st_mtime)


def process(drop: Path, root: Path, command: list[str]) -> Path:
    """Ingest one drop with command + [its dir]; returns where it ended up."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    work = root / "processing" / f"{stamp}_{drop.name}"
    shutil.move(drop, work)
    with (work / "log.txt").open("w") as log:
        code = subprocess.run(
            [*command, str(work)], stdout=log, stderr=subprocess.STDOUT
        ).returncode
    state = {0: "processed", NEEDS_REVIEW: "held"}.get(code, "failed")
    done = root / state / work.name
    shutil.move(work, done)
    return done


@app.command()
def main(
    root: Annotated[Path, typer.Argument(help="Holds inbox/ and where drops go")],
    env_file: Annotated[
        Path, typer.Option(help="The dev stack's .env")
    ] = COMPOSE_FILE.parent / ".env",
    catalog_index: Annotated[
        Optional[Path],
        typer.Option(help="The doc server's saved catalog, to read files in place"),
    ] = None,
    journals_dir: Annotated[
        Optional[Path],
        typer.Option(help="The doc server's journals dir, with --catalog-index"),
    ] = None,
    backup_root: Annotated[
        Path, typer.Option(help="Each ingest backs up into a dated dir here")
    ] = Path("~/geochem-refresh-backups").expanduser(),
    interval: Annotated[int, typer.Option(help="Seconds between looks")] = 60,
    once: Annotated[bool, typer.Option(help="Look once and exit")] = False,
):
    if (catalog_index is None) != (journals_dir is None):
        raise typer.BadParameter("pass --catalog-index and --journals-dir together")
    for state in STATES:
        (root / state).mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "minmodkg.etl.geochem_ingest"]
    command += ["--env-file", str(env_file), "--backup-root", str(backup_root)]
    command += ["--strict", "--yes"]
    if catalog_index and journals_dir:
        command += ["--catalog-index", str(catalog_index)]
        command += ["--journals-dir", str(journals_dir)]

    typer.echo(f"Watching {root / 'inbox'}")
    while True:
        for drop in ready_drops(root):
            typer.echo(f"Ingesting {drop.name}")
            done = process(drop, root, command)
            typer.echo(f"  -> {done}")
        if once:
            return
        time.sleep(interval)


if __name__ == "__main__":
    app()
