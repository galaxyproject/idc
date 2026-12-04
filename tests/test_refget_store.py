"""The IDC RefgetStore (scripts/refget_store.py), on real FASTA files with gtars."""
import csv
import gzip
import sys
from pathlib import Path

import pytest

# The RefgetStore is gtars' format, so there is nothing to test without it.
gtars_refget = pytest.importorskip("gtars.refget")
RefgetStore = gtars_refget.RefgetStore
digest_fasta = gtars_refget.digest_fasta

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import refget_store as rs  # noqa: E402

TOY = ">chr1\nACGTACGTAC\n>chr2\nGGGGCCCC\n"


@pytest.fixture
def cvmfs(tmp_path):
    """A CVMFS root with two all_fasta rows for the same sequences and one for a subset."""
    root = tmp_path / "cvmfs"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "toy.fa").write_text(TOY)
    (data / "toy_copy.fa.gz").write_bytes(gzip.compress(TOY.replace("ACGTACGTAC", "ACGTA\nCGTAC").encode()))
    (data / "toy_chr1.fa").write_text(TOY.split(">chr2")[0])
    (root / "config").mkdir()
    loc_rows = [
        "#value\tdbkey\tname\tpath",
        f"toy\ttoyDb\tToy genome\t{data / 'toy.fa'}",
        f"toy_copy\ttoyDb\tToy genome, again\t{data / 'toy_copy.fa.gz'}",
        f"toy_chr1\ttoyDb\tToy chr1\t{data / 'toy_chr1.fa'}",
    ]
    (root / "config" / "all_fasta.loc").write_text("\n".join(loc_rows) + "\n")
    return root


def test_sync_adds_each_row_once_under_its_value(cvmfs):
    assert rs.main(["--cvmfs-root", str(cvmfs), "sync"]) == 0
    store = RefgetStore.open_local(str(cvmfs / "refget"))
    toy = digest_fasta(str(cvmfs / "data" / "toy.fa")).digest

    assert rs.collection_digest(store, "toy") == toy
    assert rs.collection_digest(store, "toy_copy") == toy  # same sequences, other wrapping and gzip
    assert rs.collection_digest(store, "toy_chr1") not in (None, toy)
    # Both rows holding the toy sequences are in its metadata; the alias stays unique.
    fhr = store.get_fhr_metadata(toy).to_dict()
    assert fhr["genome"] == "toyDb"
    assert fhr["documentation"] == "Toy genome"
    assert "masking" not in fhr
    assert [row["value"] for row in fhr["galaxy"]["all_fasta"]] == ["toy", "toy_copy"]
    assert fhr["galaxy"]["all_fasta"][0] == {
        "value": "toy",
        "dbkey": "toyDb",
        "name": "Toy genome",
        "path": str(cvmfs / "data" / "toy.fa"),
        "soft_masked": False,
    }


def test_sync_skips_rows_already_in_the_store(cvmfs, capsys):
    rs.main(["--cvmfs-root", str(cvmfs), "sync"])
    (cvmfs / "data" / "toy.fa").unlink()  # a second run must not read it again
    capsys.readouterr()
    assert rs.main(["--cvmfs-root", str(cvmfs), "sync"]) == 0
    assert "0 added, 3 already there, 0 left out; 0 descriptions updated" in capsys.readouterr().out


def test_sync_warns_about_rows_without_a_file_and_adds_the_rest(cvmfs, capsys):
    (cvmfs / "data" / "toy.fa").unlink()
    assert rs.main(["--cvmfs-root", str(cvmfs), "sync"]) == 0
    out, err = capsys.readouterr()
    assert "::warning:: all_fasta 'toy': no file at" in err
    assert "2 added, 0 already there, 1 left out" in out
    store = RefgetStore.open_local(str(cvmfs / "refget"))
    assert rs.collection_digest(store, "toy") is None


def test_sync_leaves_out_corrupt_and_empty_fastas_and_adds_the_rest(cvmfs, capsys):
    """One bad legacy file must not abort the publish transaction."""
    data = cvmfs / "data"
    (data / "truncated.fa.gz").write_bytes(gzip.compress(TOY.encode())[:-12])
    (data / "empty.fa").write_text("")
    with open(cvmfs / "config" / "all_fasta.loc", "a") as loc:
        loc.write(f"truncated\tdb\tTruncated\t{data / 'truncated.fa.gz'}\n")
        loc.write(f"empty\tdb\tEmpty\t{data / 'empty.fa'}\n")
    assert rs.main(["--cvmfs-root", str(cvmfs), "sync"]) == 0
    out, err = capsys.readouterr()
    assert "::warning:: all_fasta 'truncated': cannot read" in err
    assert "::warning:: all_fasta 'empty':" in err and "holds no sequences" in err
    assert "3 added, 0 already there, 2 left out" in out
    store = RefgetStore.open_local(str(cvmfs / "refget"))
    assert rs.collection_digest(store, "truncated") is None
    assert rs.collection_digest(store, "empty") is None


def test_loc_rows_with_the_wrong_column_count_or_a_repeated_value_are_skipped(tmp_path, capsys):
    loc = tmp_path / "all_fasta.loc"
    loc.write_text("a\tdb\tA\t/a.fa\nb\tdb\t/b.fa\na\tdb\tA again\t/a2.fa\n\n")
    assert rs.read_all_fasta_loc(loc) == [rs.LocRow("a", "db", "A", "/a.fa")]
    err = capsys.readouterr().err
    assert f"{loc}:2: expected 4 tab-separated columns" in err
    assert f"{loc}:3: value 'a' is listed again" in err


def test_manifest_describes_each_row_with_its_request_and_digest(cvmfs, tmp_path):
    requests = tmp_path / "repo" / "data-managers"
    (requests / "all_fasta").mkdir(parents=True)
    (requests / "all_fasta" / "toy.yaml").write_text(
        "params:\n"
        "  reference_source:\n"
        "    reference_source_selector: ncbi\n"
        "    requested_identifier: GCF_000000001.1\n"
        "description: The toy genome\n"
    )
    rs.main(["--cvmfs-root", str(cvmfs), "sync"])
    outdir = tmp_path / "galaxy-idc"
    assert rs.main(["--cvmfs-root", str(cvmfs), "manifest", "--outdir", str(outdir), "--requests", str(requests)]) == 0

    with open(outdir / "sources.csv", newline="") as fh:
        rows = {row["name"]: row for row in csv.DictReader(fh)}
    toy = digest_fasta(str(cvmfs / "data" / "toy.fa")).digest
    assert rows["toy"] == {
        "fasta": str(cvmfs / "data" / "toy.fa"),
        "name": "toy",
        "source": "NCBI",
        "genome_assembly": "",
        "accession": "GCF_000000001.1",
        "dbkey": "toyDb",
        "description": "The toy genome",
        "seqcol_digest": toy,
        "request": f"{rs.REPO_URL}/data-managers/all_fasta/toy.yaml",
    }
    # No request: the loc row's name, and no provenance.
    assert rows["toy_copy"]["description"] == "Toy genome, again"
    assert rows["toy_copy"]["request"] == rows["toy_copy"]["source"] == ""
    assert "sample_table_index: name" in (outdir / "project_config.yaml").read_text()


def test_manifest_digests_genomes_without_a_store_only_when_asked(cvmfs, tmp_path):
    outdir = tmp_path / "out"
    rs.main(["--cvmfs-root", str(cvmfs), "manifest", "--outdir", str(outdir), "--requests", str(tmp_path)])
    with open(outdir / "sources.csv", newline="") as fh:
        assert {row["seqcol_digest"] for row in csv.DictReader(fh)} == {""}

    rs.main(["--cvmfs-root", str(cvmfs), "manifest", "--outdir", str(outdir), "--requests", str(tmp_path), "--digest"])
    with open(outdir / "sources.csv", newline="") as fh:
        digests = {row["name"]: row["seqcol_digest"] for row in csv.DictReader(fh)}
    assert digests["toy"] == digests["toy_copy"] == digest_fasta(str(cvmfs / "data" / "toy.fa")).digest
    assert not (cvmfs / "refget").exists()


def test_provenance_of_legacy_genomes():
    assert rs.provenance(None, {"source": "ucsc", "dbkey": "dm6"}) == {"source": "UCSC", "genome_assembly": "dm6"}
    assert rs.provenance(None, {"source": "NC_021902"}) == {"source": "NCBI", "accession": "NC_021902"}
    assert rs.provenance(None, {"source": "https://x/y.fna"}) == {"source": "https://x/y.fna"}
    assert rs.provenance(None, None) == {}


def test_manifest_takes_the_digest_a_request_pins_when_the_store_has_none(cvmfs, tmp_path):
    requests = tmp_path / "data-managers"
    (requests / "all_fasta").mkdir(parents=True)
    (requests / "all_fasta" / "toy.yaml").write_text("seqcol:\n  toy.fa: " + "P" * 32 + "\n")
    outdir = tmp_path / "out"
    rs.main(["--cvmfs-root", str(cvmfs), "manifest", "--outdir", str(outdir), "--requests", str(requests)])
    with open(outdir / "sources.csv", newline="") as fh:
        digests = {row["name"]: row["seqcol_digest"] for row in csv.DictReader(fh)}
    assert digests == {"toy": "P" * 32, "toy_copy": "", "toy_chr1": ""}


def _sync(cvmfs, requests=None, genomes=None):
    argv = ["--cvmfs-root", str(cvmfs), "sync"]
    if requests is not None:
        argv += ["--requests", str(requests)]
    argv += ["--genomes", str(genomes if genomes is not None else cvmfs / "no-genomes.yml")]
    assert rs.main(argv) == 0
    return RefgetStore.open_local(str(cvmfs / "refget"))


def _fhr(store, value):
    return store.get_fhr_metadata(rs.collection_digest(store, value)).to_dict()


def test_sync_describes_each_genome_from_its_request(cvmfs, tmp_path):
    requests = tmp_path / "repo" / "data-managers"
    (requests / "all_fasta").mkdir(parents=True)
    (requests / "all_fasta" / "toy.yaml").write_text(
        "params:\n"
        "  reference_source:\n"
        "    reference_source_selector: ncbi\n"
        "    requested_identifier: GCF_000001405.40\n"
        "description: The toy genome\n"
        "doi: https://doi.org/10.1000/toy\n"
    )
    (requests / "all_fasta" / "toy_chr1.yaml").write_text(
        "params:\n"
        "  reference_source:\n"
        "    reference_source_selector: ucsc\n"
        "    requested_dbkey: toyDb\n"
    )
    store = _sync(cvmfs, requests)

    fhr = _fhr(store, "toy")
    assert {key: value for key, value in fhr.items() if key != "galaxy"} == {
        "genome": "toyDb",
        "documentation": "The toy genome",
        "scholarlyArticle": "10.1000/toy",
        "assemblySource": "NCBI",
        "accessionID": {
            "name": "GCF_000001405.40",
            "url": "https://www.ncbi.nlm.nih.gov/datasets/genome/GCF_000001405.40/",
        },
        "version": "40",
    }
    toy, toy_copy = fhr["galaxy"]["all_fasta"]
    assert toy["request"] == f"{rs.REPO_URL}/data-managers/all_fasta/toy.yaml"
    assert "request" not in toy_copy

    chr1 = _fhr(store, "toy_chr1")
    assert chr1["assemblySource"] == "UCSC"
    assert chr1["relatedLink"] == ["https://hgdownload.soe.ucsc.edu/goldenPath/toyDb/bigZips/"]
    assert chr1["documentation"] == "Toy chr1"


def test_sync_rewrites_a_description_only_when_it_changes(cvmfs, tmp_path, capsys):
    requests = tmp_path / "data-managers"
    (requests / "all_fasta").mkdir(parents=True)
    request = requests / "all_fasta" / "toy.yaml"
    request.write_text("description: First\n")
    _sync(cvmfs, requests)
    store = _sync(cvmfs, requests)
    assert "0 added, 3 already there, 0 left out; 0 descriptions updated" in capsys.readouterr().out

    request.write_text("description: Second\nparams:\n  reference_source:\n    reference_source_selector: url\n"
                       "    user_url: https://example.org/toy.fa.gz\n")
    store = _sync(cvmfs, requests)
    assert "1 descriptions updated" in capsys.readouterr().out
    fhr = _fhr(store, "toy")
    assert fhr["documentation"] == "Second"
    assert fhr["relatedLink"] == ["https://example.org/toy.fa.gz"]
    # Whether the file is soft-masked was found when it was added, and is kept.
    assert fhr["galaxy"]["all_fasta"][0]["soft_masked"] is False


def test_sync_describes_older_genomes_from_genomes_yml(cvmfs, tmp_path):
    genomes = tmp_path / "genomes.yml"
    genomes.write_text("genomes:\n  - id: toy_chr1\n    dbkey: toyDb\n    source: NC_021902\n    description:\n")
    fhr = _fhr(_sync(cvmfs, tmp_path, genomes), "toy_chr1")
    assert fhr["accessionID"] == {"name": "NC_021902", "url": "https://www.ncbi.nlm.nih.gov/nuccore/NC_021902"}
    assert "version" not in fhr
    assert fhr["documentation"] == "Toy chr1"


def test_masking_is_soft_masked_only_when_every_copy_is(cvmfs, tmp_path):
    data = cvmfs / "data"
    (data / "toy.fa").write_text(TOY.replace("ACGTACGTAC", "ACGTacgtac"))
    store = _sync(cvmfs, tmp_path)
    fhr = _fhr(store, "toy")
    assert [row["soft_masked"] for row in fhr["galaxy"]["all_fasta"]] == [True, False]
    assert "masking" not in fhr  # the gzipped copy has no lowercase bases

    (data / "lower.fa.gz").write_bytes(gzip.compress(b">chr1\nacgt\n"))
    with open(cvmfs / "config" / "all_fasta.loc", "a") as loc:
        loc.write(f"lower\tdb\tLower\t{data / 'lower.fa.gz'}\n")
    assert _fhr(_sync(cvmfs, tmp_path), "lower")["masking"] == "soft-masked"


def test_soft_masking_ignores_lowercase_headers(tmp_path):
    fasta = tmp_path / "x.fa"
    fasta.write_text(">chr1 lowercase description\nACGT\n>chr2\nNNNN")
    assert rs.is_soft_masked(str(fasta)) is False
    fasta.write_text(">chr1\nACGT\n>chr2\nNNNa")  # a last line without a newline still counts
    assert rs.is_soft_masked(str(fasta)) is True
    assert rs.is_soft_masked(str(tmp_path / "missing.fa")) is None
