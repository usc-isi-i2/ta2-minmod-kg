from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import httpx
import pypdf
import pytest
from minmodkg.etl import geochem_drop
from minmodkg.etl.geochem_catalog import CatalogEntry, DocCatalog, LocalCatalog
from minmodkg.etl.geochem_drop import cited_supplements, extract, pdf_text, scan
from minmodkg.etl.geochem_refresh import print_drop, unpack_supplements


def write_paper(root: Path, paper_id: str, doi: str | None, **extra) -> Path:
    path = root / f"geochem_{paper_id}.canonical.jsonld"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "paper_id": paper_id,
        "paper_doi": doi,
        "paper_title": f"Title of {paper_id}",
    }
    path.write_text(json.dumps(doc | extra))
    return path


def touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture(autouse=True)
def fake_pdf_text(monkeypatch):
    # a "PDF" here is a text file holding what its first pages would say
    monkeypatch.setattr(geochem_drop, "pdf_text", lambda pdf: pdf.read_text())


def test_pdf_text_skips_a_page_pypdf_cannot_parse(monkeypatch, tmp_path):
    # pypdf stops on a page with too many tokens (a dense figure); the text of
    # the other pages still identifies the paper
    class Page:
        def __init__(self, text):
            self.text = text

        def extract_text(self):
            if self.text is None:
                raise pypdf.errors.LimitReachedError(
                    "Reached maximum number of tokens per stream."
                )
            return self.text

    class Reader:
        def __init__(self, path):
            self.pages = [Page("A new genetic model"), Page(None), Page("p. 3")]

    monkeypatch.setattr(pypdf, "PdfReader", Reader)
    assert pdf_text(tmp_path / "paper.pdf") == "A new genetic model p. 3"


def test_shared_doi_and_paper_id_exclude_every_copy(tmp_path):
    write_paper(tmp_path, "2022_Benites_etal", "10.1/x")
    write_paper(tmp_path, "2022_Culqui_etal", "10.1/x")
    write_paper(tmp_path / "a", "2020_Yu_etal", "10.1/y")
    write_paper(tmp_path / "b", "2020_Yu_etal", "10.1/z")
    write_paper(tmp_path, "2004_Ono_etal", "10.1/ono")
    write_paper(tmp_path, "2025_Woje", None)

    drop = scan(tmp_path, frozenset({"2004_Ono_etal"}))

    assert [b.paper_id for b in drop.bundles] == ["2025_Woje"]
    assert set(drop.excluded) == {
        "2022_Benites_etal",
        "2022_Culqui_etal",
        "2020_Yu_etal",
        "2004_Ono_etal",
    }
    assert "10.1/x" in drop.excluded["2022_Benites_etal"]
    assert drop.without_doi == ["2025_Woje"]


def test_pdf_found_by_paper_id_or_doi_and_checked(tmp_path):
    write_paper(tmp_path / "jsonld", "2004_Ono_etal", "10.1111/j.1751")
    write_paper(tmp_path / "jsonld", "2011_Ye_etal", "10.1016/j.ye")
    write_paper(tmp_path / "jsonld", "2016_Bonnet_etal", "10.1016/j.bonnet")
    write_paper(tmp_path / "jsonld", "2018_Yuan_etal", "10.1016/j.yuan")
    touch(tmp_path / "pdfs/2004_Ono_etal.pdf", "doi: 10.1111/j.1751-blah")
    touch(tmp_path / "lib/10.1016_j.ye/paper.pdf", "TITLE OF 2011_YE_ETAL")
    touch(tmp_path / "pdfs/2016_Bonnet_etal.pdf", "some other paper")
    touch(tmp_path / "pdfs/2018_Yuan_etal.pdf", "")

    found = {b.paper_id: b for b in scan(tmp_path).bundles}

    assert found["2004_Ono_etal"].pdf_status == "doi"
    assert found["2011_Ye_etal"].pdf == tmp_path / "lib/10.1016_j.ye/paper.pdf"
    assert found["2011_Ye_etal"].pdf_status == "title"
    assert found["2016_Bonnet_etal"].pdf is None
    assert found["2016_Bonnet_etal"].pdf_status.startswith("mismatch")
    assert found["2018_Yuan_etal"].pdf_status == "no-text"


def test_supplements_and_workbook(tmp_path):
    doc = {
        "deposits": [
            {"samples": [{"reference": {"source": "supp:table1.xlsx"}}]},
            {"artifact_path": "supp:dir/table2.csv", "note": "supp:figure.png"},
        ]
    }
    write_paper(tmp_path / "jsonld", "2016_Frenzel_etal", "10.1/f", **doc)
    touch(tmp_path / "other/table1.xlsx")
    touch(tmp_path / "by_paper/2016_Frenzel_etal/table1.xlsx")
    touch(tmp_path / "extraction_2016_Frenzel_etal.xlsx")

    (b,) = scan(tmp_path).bundles

    assert b.supplements == [tmp_path / "by_paper/2016_Frenzel_etal/table1.xlsx"]
    assert b.missing_supplements == ["table2.csv"]
    assert b.workbook == tmp_path / "extraction_2016_Frenzel_etal.xlsx"
    assert b.pdf is None and b.pdf_status == "missing"


def test_cited_supplements_keeps_first_seen_order():
    doc = [
        {"source": "supp:b.xlsx"},
        {"source": "supp:a.xls"},
        {"source": "supp:b.xlsx"},
    ]
    assert cited_supplements(doc) == ["b.xlsx", "a.xls"]


def test_pdf_under_another_name_found_by_doi(tmp_path):
    write_paper(tmp_path, "2023_Soster_etal", "10.1/soster")
    write_paper(tmp_path, "2016_George_etal", "10.1/george")
    touch(tmp_path / "pdfs/2023_Soster_etal1.pdf", "https://doi.org/10.1/soster")
    touch(tmp_path / "pdfs/2016_George_etal.pdf", "10.1/george")

    found = {b.paper_id: b for b in scan(tmp_path).bundles}

    assert found["2023_Soster_etal"].pdf == tmp_path / "pdfs/2023_Soster_etal1.pdf"
    assert found["2023_Soster_etal"].pdf_status == "doi, other name"
    assert found["2016_George_etal"].pdf_status == "doi"


def test_supplement_under_its_published_name(tmp_path):
    # extractions cite a publisher's file as <paper_id>_<name>
    cited = "2025D_Wang_etal_B38269_SuppFile2.xlsx"
    write_paper(tmp_path, "2025D_Wang_etal", "10.1/wang", source=f"supp:{cited}")
    published = touch(tmp_path / "supp/B38269_SuppFile2.xlsx", "sheet")

    (b,) = scan(tmp_path).bundles

    assert b.missing_supplements == [] and b.supplements == []
    assert b.renamed == [(published, cited)]
    unpack_supplements(geochem_drop.Drop([b], {}), tmp_path / "out")
    assert b.supplements == [tmp_path / "out/2025D_Wang_etal" / cited]
    assert b.supplements[0].read_text() == "sheet"


def test_supplement_inside_a_publisher_archive(tmp_path):
    def zipped(name: str, member: str) -> Path:
        archive = tmp_path / "supp" / name
        archive.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr(member, "sheet")
        return archive

    # <paper_id>_supp_<member name>
    kev = "2024_Kevrekidis_etal_supp_Table_S4_Geochemical_analyses_TVR_samples.xlsx"
    write_paper(tmp_path, "2024_Kevrekidis_etal", "10.1/kev", source=f"supp:{kev}")
    kev_zip = zipped(
        "minerals-14-00885-s001.zip", "S/Table_S4_Geochemical_analyses_TVR_samples.xlsx"
    )
    # <paper_id>_<archive stem>_<member>, in another case than the archive
    wei = "2025_Wei_etal_5201_Appendices_Wei Chen-Appendix Tables.xlsx"
    write_paper(tmp_path, "2025_Wei_etal", "10.1/wei", source=f"supp:{wei}")
    wei_zip = zipped("5201_appendices.zip", "Wei Chen-Appendix Tables.xlsx")

    found = {b.paper_id: b for b in scan(tmp_path).bundles}

    assert found["2024_Kevrekidis_etal"].archived == [
        (kev_zip, "S/Table_S4_Geochemical_analyses_TVR_samples.xlsx", kev)
    ]
    assert found["2025_Wei_etal"].archived == [
        (wei_zip, "Wei Chen-Appendix Tables.xlsx", wei)
    ]


def test_published_name_needs_this_papers_prefix(tmp_path):
    cited = "2025_Lang_etal_B38406_SuppTabs.xlsx"
    write_paper(tmp_path, "2025_Other_etal", "10.1/other", source=f"supp:{cited}")
    touch(tmp_path / "supp/B38406_SuppTabs.xlsx")

    (b,) = scan(tmp_path).bundles

    assert b.renamed == [] and b.missing_supplements == [cited]


def test_supplement_inside_an_archive(tmp_path):
    cited = "2020B_Cave_etal_supp_Supplementary Data_Table S2.xlsx"
    write_paper(tmp_path, "2020B_Cave_etal", "10.1/cave", source=f"supp:{cited}")
    archive = tmp_path / "Spreadsheets/2020B_Cave_etal_supp.zip"
    archive.parent.mkdir()
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Supplementary Data/", "")
        zf.writestr("Supplementary Data/Table S2.xlsx", "sheet bytes")
        zf.writestr("__MACOSX/Supplementary Data/._Table S2.xlsx", "junk")

    (b,) = scan(tmp_path).bundles

    assert b.missing_supplements == []
    assert b.archived == [(archive, "Supplementary Data/Table S2.xlsx", cited)]
    extract(archive, "Supplementary Data/Table S2.xlsx", tmp_path / "out" / cited)
    assert (tmp_path / "out" / cited).read_text() == "sheet bytes"


class FakeCatalog:
    def __init__(self, entries: dict[str, CatalogEntry]):
        self.entries = entries

    def fetch(self, doi: str) -> CatalogEntry:
        return self.entries.get(doi, CatalogEntry())


def test_catalog_first_then_drop(tmp_path):
    doc = {"tables": [{"source": "supp:t1.xlsx"}, {"source": "supp:t2.xlsx"}]}
    write_paper(tmp_path / "drop", "2019_Ono_etal", "10.1/ono", **doc)
    write_paper(tmp_path / "drop", "2025_Woje", None, source="supp:t3.xlsx")
    drop_pdf = touch(tmp_path / "drop/2019_Ono_etal.pdf", "10.1/ono")
    touch(tmp_path / "drop/t1.xlsx")
    drop_t2 = touch(tmp_path / "drop/t2.xlsx")
    drop_t3 = touch(tmp_path / "drop/t3.xlsx")
    cat_pdf = touch(tmp_path / "cat/10.1_ono.pdf", "doi 10.1/ono")
    cat_t1 = touch(tmp_path / "cat/Supplementary_Files/t1.xlsx")
    catalog = FakeCatalog({"10.1/ono": CatalogEntry(cat_pdf, [cat_t1])})

    found = {b.paper_id: b for b in scan(tmp_path / "drop", catalog=catalog).bundles}

    ono = found["2019_Ono_etal"]
    assert ono.pdf == cat_pdf and ono.pdf != drop_pdf
    assert ono.supplements == [cat_t1, drop_t2]
    assert ono.from_catalog == ["10.1_ono.pdf", "t1.xlsx"]
    assert found["2025_Woje"].supplements == [drop_t3]
    assert found["2025_Woje"].from_catalog == []


def test_catalog_pdf_that_fails_the_check_falls_back_to_the_drop(tmp_path):
    write_paper(tmp_path / "drop", "2019_Ono_etal", "10.1/ono")
    drop_pdf = touch(tmp_path / "drop/2019_Ono_etal.pdf", "10.1/ono")
    cat_pdf = touch(tmp_path / "cat/10.1_ono.pdf", "some other paper")
    catalog = FakeCatalog({"10.1/ono": CatalogEntry(cat_pdf)})

    (b,) = scan(tmp_path / "drop", catalog=catalog).bundles

    assert b.pdf == drop_pdf and b.from_catalog == []


def test_doc_catalog_downloads_and_unpacks(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("paper_metadata.yaml", "doi: x")
        zf.writestr("Supplementary_Files/t1.xlsx", "sheet")
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/doi/10.1/ono/pdf":
            return httpx.Response(200, content=b"%PDF")
        if request.url.path == "/doi/10.1/ono/supplementary":
            return httpx.Response(200, content=buf.getvalue())
        return httpx.Response(404)

    client = httpx.Client(
        base_url="http://docs", transport=httpx.MockTransport(handler)
    )
    catalog = DocCatalog(client, tmp_path)

    entry = catalog.fetch("10.1/ono")
    assert entry.pdf is not None and entry.pdf.read_bytes() == b"%PDF"
    assert [
        p.relative_to(tmp_path / "10.1_ono/supplementary").as_posix()
        for p in entry.files
    ] == [
        "Supplementary_Files/t1.xlsx",
        "paper_metadata.yaml",
    ]
    assert catalog.fetch("10.1/ono") is entry
    assert len(requested) == 2

    missing = catalog.fetch("10.1/none")
    assert missing.pdf is None and missing.files == []


def test_local_catalog_reads_the_doc_server_index(tmp_path):
    journals = tmp_path / "journals"
    folder = journals / "Econ Geol/2019/doi.org_10.1_ono"
    pdf = touch(folder / "ono.pdf", "doi 10.1/ono")
    t1 = touch(folder / "Supplementary_Files/t1.xlsx")
    touch(folder / "Supplementary_Files/.DS_Store")
    meta = touch(folder / "paper_metadata.yaml")
    index = touch(
        tmp_path / "doi_catalog.json",
        json.dumps(
            {
                "dois": {
                    "10.1_ono": {
                        "pdf": "Econ Geol/2019/doi.org_10.1_ono/ono.pdf",
                        "metadata": [
                            "Econ Geol/2019/doi.org_10.1_ono/Supplementary_Files",
                            "Econ Geol/2019/doi.org_10.1_ono/paper_metadata.yaml",
                        ],
                    }
                }
            }
        ),
    )
    catalog = LocalCatalog(index, journals)

    assert catalog.fetch("10.1/ONO") == CatalogEntry(pdf, [t1, meta])
    assert catalog.fetch("10.1/none") == CatalogEntry()

    write_paper(tmp_path / "drop", "2019_Ono_etal", "10.1/ono", source="supp:t1.xlsx")
    (b,) = scan(tmp_path / "drop", catalog=catalog).bundles
    assert b.pdf == pdf and b.supplements == [t1]


def test_report_names_papers_without_a_workbook(tmp_path, capsys):
    write_paper(tmp_path, "2019_Ono_etal", "10.1/ono")
    write_paper(tmp_path, "2025_Woje", None)
    touch(tmp_path / "extraction_2025_Woje.xlsx")

    print_drop(scan(tmp_path))

    assert (
        "1 papers have no extraction workbook: 2019_Ono_etal" in capsys.readouterr().out
    )
