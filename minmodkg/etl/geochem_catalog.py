"""PDFs and supplementary files from the doc server's DOI catalog.

The doc server (web.minmod.isi.edu) catalogs the paper library by DOI and
serves `/doi/{doi}/pdf` and `/doi/{doi}/supplementary` (a zip) behind Basic
auth. Each DOI is downloaded once into a cache dir, the zip unpacked.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import quote

import httpx


@dataclass
class CatalogEntry:
    pdf: Optional[Path] = None
    files: list[Path] = field(default_factory=list)


class DocCatalog:
    def __init__(self, client: httpx.Client, cache_dir: Path):
        self.client = client
        self.cache_dir = cache_dir
        self.entries: dict[str, CatalogEntry] = {}

    @classmethod
    def connect(
        cls, base_url: str, user: str, password: str, cache_dir: Path
    ) -> DocCatalog:
        client = httpx.Client(
            base_url=base_url,
            auth=(user, password),
            timeout=600,
            follow_redirects=True,
        )
        return cls(client, cache_dir)

    def download(self, doi: str, kind: str, target: Path) -> bool:
        """Save /doi/{doi}/{kind} to target; False if the catalog lacks it."""
        with self.client.stream("GET", f"/doi/{quote(doi, safe='/')}/{kind}") as r:
            if r.status_code == 404:
                return False
            r.raise_for_status()
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
        return True

    def fetch(self, doi: str) -> CatalogEntry:
        if doi in self.entries:
            return self.entries[doi]
        folder = self.cache_dir / doi.replace("/", "_")
        entry = CatalogEntry()
        pdf = folder / f"{folder.name}.pdf"
        if self.download(doi, "pdf", pdf):
            entry.pdf = pdf
        archive = folder / "supplementary.zip"
        if self.download(doi, "supplementary", archive):
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(folder / "supplementary")
            entry.files = sorted(
                p for p in (folder / "supplementary").rglob("*") if p.is_file()
            )
        self.entries[doi] = entry
        return entry
