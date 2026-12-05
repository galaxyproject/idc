#!/usr/bin/env python3
"""Keep a GA4GH RefgetStore of the IDC's genomes, and describe them for RefGenie.

``sync`` adds every FASTA in ``<cvmfs-root>/config/all_fasta.loc`` that the
store doesn't have yet to ``<cvmfs-root>/refget``, a RefgetStore: static files
that any refget client can read from a CVMFS mount, and that ``refget store
serve`` serves as the seqcol API. Each genome gets one alias,
``galaxy_all_fasta:<value>``, which is unique because ``value`` is the
all_fasta key. The rest goes in the collection's FHR metadata (FAIR Headers,
the format refgenie's stores use): what the genome is and where it came from,
taken from the request that built it (or the genomes.yml entry of a genome from
before the pipeline), and under ``galaxy.all_fasta`` a list of the loc rows,
because rows with other values can hold the same sequences. Each row says
whether its file is soft-masked, which the digest can't tell. The publish job
(.ci/jenkins.sh) runs it inside the CVMFS transaction, after the imports, so
every genome the IDC publishes is in the store the moment it is served, and the
first run adds the genomes the IDC already serves. The FHR metadata of every
genome is brought up to date on each run, and only written when it changes.

A row is skipped once its alias exists, so a FASTA that is replaced under the
same value needs its alias removed first (``refget store alias rm``). A row
whose file is missing, unreadable or holds no sequences is reported and left
out, so one bad file doesn't abort the publish of everything else.

``manifest`` writes ``sources.csv`` and ``project_config.yaml`` describing the
same rows as a RefGenie registry store (refgenie/refgenie-registry
``stores/<name>/``), with the request each genome was built from, where there
is one. Run it where the IDC repository is mounted::

    python scripts/refget_store.py sync --cvmfs-root /cvmfs/idc.galaxyproject.org
    python scripts/refget_store.py manifest --outdir stores/galaxy-idc
"""
import argparse
import csv
import gzip
import json
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml
from gtars.refget import FhrMetadata, RefgetStore, digest_fasta

ALIAS_NAMESPACE = "galaxy_all_fasta"
DEFAULT_CVMFS_ROOT = "/cvmfs/idc.galaxyproject.org"
REPO_ROOT = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/galaxyproject/idc/blob/main"
MANIFEST_COLUMNS = [
    "fasta",
    "name",
    "source",
    "genome_assembly",
    "accession",
    "dbkey",
    "description",
    "seqcol_digest",
    "request",
]
NCBI_ASSEMBLY_URL = "https://www.ncbi.nlm.nih.gov/datasets/genome/{}/"
NCBI_NUCCORE_URL = "https://www.ncbi.nlm.nih.gov/nuccore/{}"
UCSC_DOWNLOADS_URL = "https://hgdownload.soe.ucsc.edu/goldenPath/{}/bigZips/"
FASTA_HEADER = re.compile(rb"^>.*$", re.MULTILINE)
LOWERCASE = re.compile(rb"[a-z]")
DOI_PREFIX = re.compile(r"^(https?://(dx\.)?doi\.org/|doi:)", re.IGNORECASE)


@dataclass(frozen=True)
class LocRow:
    value: str
    dbkey: str
    name: str
    path: str

    def as_fhr(self) -> dict[str, str]:
        return {"value": self.value, "dbkey": self.dbkey, "name": self.name, "path": self.path}


def warn(message: str) -> None:
    print(f"::warning:: {message}", file=sys.stderr)


def read_all_fasta_loc(loc: Path) -> list[LocRow]:
    """The rows of an all_fasta .loc file (value, dbkey, name, path), first one per value."""
    rows: dict[str, LocRow] = {}
    for number, line in enumerate(loc.read_text().splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 4:
            warn(f"{loc}:{number}: expected 4 tab-separated columns, got {len(fields)}; skipped")
            continue
        row = LocRow(*(field.strip() for field in fields))
        if row.value in rows:
            warn(f"{loc}:{number}: value {row.value!r} is listed again; the first row is used")
            continue
        rows[row.value] = row
    return list(rows.values())


def open_store(path: Path) -> RefgetStore:
    store = RefgetStore.open_local(str(path)) if (path / "rgstore.json").exists() else RefgetStore.on_disk(str(path))
    store.set_quiet(True)
    return store


def collection_digest(store: RefgetStore, value: str) -> str | None:
    meta = store.get_collection_metadata_by_alias(ALIAS_NAMESPACE, value)
    return meta.digest if meta is not None else None


def add_row(store: RefgetStore, row: LocRow) -> str | None:
    """Add the row's FASTA to the store under its alias; its digest, or None if it can't be added."""
    if not Path(row.path).is_file():
        warn(f"all_fasta {row.value!r}: no file at {row.path}; not added to the RefgetStore")
        return None
    try:
        meta, _ = store.add_sequence_collection_from_fasta(row.path)
    except OSError as exc:
        warn(f"all_fasta {row.value!r}: cannot read {row.path} as FASTA ({exc}); not added to the RefgetStore")
        return None
    if meta.n_sequences == 0:
        warn(f"all_fasta {row.value!r}: {row.path} holds no sequences; not added to the RefgetStore")
        return None
    store.add_collection_alias(ALIAS_NAMESPACE, row.value, meta.digest)
    print(f"added {row.value}: {meta.digest} ({meta.n_sequences} sequences)")
    return meta.digest


def is_soft_masked(path: str) -> bool | None:
    """Whether the FASTA has lowercase bases; None if it can't be read.

    The seqcol digest ignores case, so this is the only way to know. Reads
    until the first lowercase base, which in a soft-masked genome is near the
    start; an unmasked one is read to the end. Hard masking (repeats replaced
    by N) looks the same as no masking, so this says nothing about it.
    """
    try:
        with open(path, "rb") as fh:
            compressed = fh.read(2) == b"\x1f\x8b"
        with gzip.open(path, "rb") if compressed else open(path, "rb") as fh:
            tail = b""
            while chunk := fh.read(1 << 22):
                chunk = tail + chunk
                cut = chunk.rfind(b"\n") + 1
                lines, tail = chunk[:cut], chunk[cut:]
                if LOWERCASE.search(FASTA_HEADER.sub(b"", lines)):
                    return True
            return bool(LOWERCASE.search(FASTA_HEADER.sub(b"", tail)))
    except (OSError, EOFError) as exc:
        warn(f"cannot tell whether {path} is soft-masked ({exc})")
        return None


def sync(cvmfs_root: Path, store_path: Path, requests_dir: Path, genomes_yml: Path) -> int:
    rows = read_all_fasta_loc(cvmfs_root / "config" / "all_fasta.loc")
    requests = read_requests(requests_dir)
    legacy = read_legacy_genomes(genomes_yml)
    store = open_store(store_path)
    added = present = failed = 0
    soft_masked: dict[str, bool | None] = {}
    by_digest: dict[str, list[LocRow]] = {}
    for row in rows:
        digest = collection_digest(store, row.value)
        if digest is not None:
            present += 1
        else:
            digest = add_row(store, row)
            if digest is None:
                failed += 1
                continue
            soft_masked[row.value] = is_soft_masked(row.path)
            added += 1
        by_digest.setdefault(digest, []).append(row)
    described = sum(
        describe_collection(store, digest, group, requests, legacy, soft_masked) for digest, group in by_digest.items()
    )
    print(
        f"RefgetStore {store_path}: {added} added, {present} already there, {failed} left out; "
        f"{described} descriptions updated"
    )
    return 0


def read_requests(requests_dir: Path) -> dict[str, tuple[str, dict]]:
    """all_fasta requests by value: (path relative to the repository, request)."""
    requests = {}
    for path in sorted((requests_dir / "all_fasta").glob("*.y*ml")):
        requests[path.stem] = (str(path.relative_to(requests_dir.parent)), yaml.safe_load(path.read_text()) or {})
    return requests


def read_legacy_genomes(genomes_yml: Path) -> dict[str, dict]:
    """The Jenkins-era genomes.yml entries by id."""
    if not genomes_yml.is_file():
        return {}
    doc = yaml.safe_load(genomes_yml.read_text()) or {}
    return {str(genome["id"]): genome for genome in doc.get("genomes") or [] if genome.get("id")}


def provenance(request: dict | None, legacy: dict | None) -> dict[str, str]:
    """source, genome_assembly and accession, from the request or the genomes.yml entry."""
    if request is not None:
        reference = (request.get("params") or {}).get("reference_source") or {}
        selector = reference.get("reference_source_selector")
        if selector == "ucsc":
            return {"source": "UCSC", "genome_assembly": str(reference.get("requested_dbkey", ""))}
        if selector == "ncbi":
            return {"source": "NCBI", "accession": str(reference.get("requested_identifier", ""))}
        if selector == "url":
            return {"source": str(reference.get("user_url", ""))}
        return {}
    if legacy is not None:
        source = str(legacy.get("source") or "")
        if source == "ucsc":
            return {"source": "UCSC", "genome_assembly": str(legacy.get("dbkey", ""))}
        if source.startswith(("http://", "https://", "ftp://")):
            return {"source": source}
        if source:
            return {"source": "NCBI", "accession": source}
    return {}


def fhr_fields(request: dict | None, legacy: dict | None, name: str) -> dict:
    """What the genome is and where it came from, as FHR fields, from its request or genomes.yml entry.

    Follows refgenie-registry's genome_to_fhr: ``accessionID`` with its NCBI
    page, ``version`` from a GCA_/GCF_ accession, and the ``assemblySource``
    extension that gtars keeps.
    """
    described = request if request is not None else legacy or {}
    fields: dict = {"documentation": str(described.get("description") or name)}
    if doi := described.get("doi"):
        fields["scholarlyArticle"] = DOI_PREFIX.sub("", str(doi).strip())
    origin = provenance(request, legacy)
    source = origin.get("source")
    if source == "UCSC":
        fields["assemblySource"] = "UCSC"
        if assembly := origin.get("genome_assembly"):
            fields["relatedLink"] = [UCSC_DOWNLOADS_URL.format(assembly)]
    elif source == "NCBI":
        fields["assemblySource"] = "NCBI"
        if accession := origin.get("accession"):
            assembly = re.match(r"^GC[AF]_\d+\.(\d+)$", accession)
            url = NCBI_ASSEMBLY_URL if assembly else NCBI_NUCCORE_URL
            fields["accessionID"] = {"name": accession, "url": url.format(accession)}
            if assembly:
                fields["version"] = assembly.group(1)
    elif source:
        fields["relatedLink"] = [source]
    return fields


def describe_collection(
    store: RefgetStore,
    digest: str,
    rows: list[LocRow],
    requests: dict[str, tuple[str, dict]],
    legacy: dict[str, dict],
    soft_masked: dict[str, bool | None],
) -> bool:
    """Bring the collection's FHR metadata up to date with ``rows``; whether it changed.

    The genome-level fields come from the first row with a request or a
    genomes.yml entry. Fields this doesn't manage are kept.
    """
    existing = store.get_fhr_metadata(digest)
    old = existing.to_dict() if existing is not None else {}
    known = {(r.get("value"), r.get("path")): r for r in (old.get("galaxy") or {}).get("all_fasta") or []}
    entries = []
    for row in rows:
        entry: dict = row.as_fhr()
        if row.value in requests:
            entry["request"] = f"{REPO_URL}/{requests[row.value][0]}"
        masked = soft_masked.get(row.value, known.get((row.value, row.path), {}).get("soft_masked"))
        if masked is not None:
            entry["soft_masked"] = masked
        entries.append(entry)

    described = next((row for row in rows if row.value in requests or row.value in legacy), rows[0])
    request = requests[described.value][1] if described.value in requests else None
    fhr = {**old, "genome": described.dbkey, **fhr_fields(request, legacy.get(described.value), described.name)}
    fhr["galaxy"] = {**(old.get("galaxy") or {}), "all_fasta": entries}
    masking = [entry["soft_masked"] for entry in entries if "soft_masked" in entry]
    if masking and all(masking):
        fhr["masking"] = "soft-masked"
    elif masking:
        # Not soft-masked, or only some copies are: FHR can't say which.
        fhr.pop("masking", None)
    if fhr == old:
        return False
    # FhrMetadata only reads JSON from a file.
    with tempfile.NamedTemporaryFile("w", suffix=".fhr.json") as fh:
        json.dump(fhr, fh)
        fh.flush()
        store.set_fhr_metadata(digest, FhrMetadata.from_json(fh.name))
    return True


def manifest_rows(
    rows: list[LocRow],
    store: RefgetStore | None,
    requests: dict[str, tuple[str, dict]],
    legacy: dict[str, dict],
    digest: bool = False,
) -> list[dict[str, str]]:
    out = []
    for row in rows:
        request_path, request = requests.get(row.value, (None, None))
        seqcol = collection_digest(store, row.value) if store is not None else None
        if seqcol is None:
            seqcol = ((request or {}).get("seqcol") or {}).get(Path(row.path).name)
        if seqcol is None and digest:
            if Path(row.path).is_file():
                seqcol = digest_fasta(row.path).digest
            else:
                warn(f"all_fasta {row.value!r}: no file at {row.path}; no seqcol digest")
        record = {
            "fasta": row.path,
            "name": row.value,
            "dbkey": row.dbkey,
            "description": (request or {}).get("description") or row.name,
            "seqcol_digest": seqcol or "",
            "request": f"{REPO_URL}/{request_path}" if request_path else "",
            **provenance(request, legacy.get(row.value)),
        }
        out.append({column: record.get(column, "") for column in MANIFEST_COLUMNS})
    return out


def manifest(
    cvmfs_root: Path, store_path: Path, outdir: Path, requests_dir: Path, genomes_yml: Path, digest: bool
) -> int:
    rows = read_all_fasta_loc(cvmfs_root / "config" / "all_fasta.loc")
    store = open_store(store_path) if (store_path / "rgstore.json").exists() else None
    records = manifest_rows(rows, store, read_requests(requests_dir), read_legacy_genomes(genomes_yml), digest)
    outdir.mkdir(parents=True, exist_ok=True)
    with open(outdir / "sources.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=MANIFEST_COLUMNS)
        writer.writeheader()
        writer.writerows(records)
    (outdir / "project_config.yaml").write_text(
        "pep_version: 2.1.0\nsample_table: sources.csv\nsample_table_index: name\n"
    )
    print(f"{len(records)} genomes written to {outdir / 'sources.csv'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cvmfs-root", type=Path, default=Path(DEFAULT_CVMFS_ROOT), help="IDC CVMFS repository root")
    parser.add_argument("--store", type=Path, help="RefgetStore directory (default: <cvmfs-root>/refget)")
    sources = argparse.ArgumentParser(add_help=False)
    sources.add_argument(
        "--requests", type=Path, default=REPO_ROOT / "data-managers", help="The repository's data-managers/ directory"
    )
    sources.add_argument(
        "--genomes", type=Path, default=REPO_ROOT / "genomes.yml", help="The repository's genomes.yml (older genomes)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", parents=[sources], help="Add the all_fasta genomes the store doesn't have yet")
    to_manifest = commands.add_parser("manifest", parents=[sources], help="Write a RefGenie registry store (sources.csv)")
    to_manifest.add_argument("--outdir", type=Path, required=True, help="Directory for sources.csv and project_config.yaml")
    to_manifest.add_argument(
        "--digest", action="store_true", help="Compute the seqcol digest of genomes that aren't in the store (reads every FASTA)"
    )
    args = parser.parse_args(argv)
    store_path = args.store or args.cvmfs_root / "refget"
    if args.command == "sync":
        return sync(args.cvmfs_root, store_path, args.requests, args.genomes)
    return manifest(args.cvmfs_root, store_path, args.outdir, args.requests, args.genomes, args.digest)


if __name__ == "__main__":
    raise SystemExit(main())
