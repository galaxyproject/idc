# Genomes

Genomes and their indexes are requested like any other reference data, with one
file per data manager run under `data-managers/`, built and published as
described in [Requesting reference data](requesting-reference-data.md). This
page covers what is specific to them.

## The genome itself

A genome is fetched by the `data_manager_fetch_genome_dbkeys_all_fasta` data
manager, which writes the `all_fasta` and `__dbkeys__` tables. The request goes
in `data-managers/all_fasta/`, named after the sequence identifier (`value` in
`all_fasta`). This can differ from the assembly's `dbkey`:

```yaml
# data-managers/all_fasta/GCF_000001405.40.yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/galaxyproject/idc/main/schemas/request.schema.json
tool_id: toolshed.g2.bx.psu.edu/repos/devteam/data_manager_fetch_genome_dbkeys_all_fasta/data_manager_fetch_genome_all_fasta_dbkey/0.0.6
data_tables:
  - all_fasta
  - __dbkeys__
params:
  dbkey_source:
    dbkey_source_selector: new
    dbkey: GCF_000001405.40
    dbkey_name: "Homo sapiens (GRCh38.p14)"
  reference_source:
    reference_source_selector: ncbi      # or ucsc, url
    requested_identifier: GCF_000001405.40
  sequence_id: GCF_000001405.40
  sequence_name: "Homo sapiens (GRCh38.p14)"
description: Human reference genome GRCh38.p14 (RefSeq)
```

`python scripts/tool_schemas.py <tool_id>` lists the other sources and options,
such as fetching from UCSC by its dbkey or from a URL. Many genomes are already
served, so check
`https://test.galaxyproject.org/api/tool_data/all_fasta` for your sequence identifier first.

A genome that is already served from outside the IDC still gets a request: the
recipe that reproduces it, with the checksum of the FASTA the data manager
writes. The build then uses the served copy only if it has that checksum. Pin
its `seqcol` digest too (`refget fasta digest <file>`): it identifies the
sequences and their names, and it's what the RefgetStore and RefGenie know the
genome by.
[`data-managers/all_fasta/hg38canon.yaml`](https://github.com/galaxyproject/idc/blob/main/data-managers/all_fasta/hg38canon.yaml)
reproduces the `hg38canon` served from `data.galaxyproject.org`: UCSC's hg38,
cut down to the canonical chromosomes in karyotypic order by the custom sort.

## Indexes

An index is built from a genome in `all_fasta`, so its request names the genome
with `depends_on` and goes in the index's table. Use the upstream request's
file stem in `depends_on`; choose the index's file stem to match the identifier
the indexer writes:

```yaml
# data-managers/bowtie2_indexes/GCF_000001405.40.yaml
tool_id: toolshed.g2.bx.psu.edu/repos/devteam/data_manager_bowtie2_index_builder/bowtie2_index_builder_data_manager/2.3.4.3
data_tables:
  - bowtie2_indexes
depends_on:
  all_fasta: GCF_000001405.40
params: {}
```

Check the pinned indexer's wrapper to see how it fills the output table's
`value`; a valid parameter schema does not establish that identity. In
particular, `hg38canon` has `all_fasta.value = hg38canon` but `dbkey = hg38`.
The SAM FASTA index builder at `1.21+galaxy0` defaults its output `value` to
the input's **dbkey**, so its request needs an explicit ID:

```yaml
# In data-managers/fasta_indexes/hg38canon.yaml
depends_on:
  all_fasta: hg38canon
params:
  sequence_id: hg38canon
```

Without this override it writes `hg38`, and the existence check cannot
recognise the result as `hg38canon`. `depends_on` wires the input; it does not
set the downstream output identifier. Check each indexer's behavior rather
than assuming all indexers use the same default.

If the genome is already served (and matches its `sha256` and `seqcol`, if pinned), the
build indexes that copy; otherwise it's fetched first, in the same workflow. A
maintainer can have the genome fetched again anyway by running `build.yml` by
hand with `rebuild_upstream` set:

```bash
gh workflow run build.yml --repo galaxyproject/idc \
  -f request=data-managers/rnastar_index2x_versioned/hg38canon.yaml -f rebuild_upstream=true
```

Each indexer needs a `CHAIN_WIRING` entry in
[`scripts/generate_build.py`](https://github.com/galaxyproject/idc/blob/main/scripts/generate_build.py)
the first time it's requested, naming the input that takes the `all_fasta`
entry. The build sets every conditional the request doesn't to the tool's
default, so the entry needs a `tool_state` only when the genome goes in on
another branch. For STAR it is

```python
("rnastar_index2x_versioned", "all_fasta"): {
    "connect_param": "all_fasta_source",
},
```

## The RefgetStore

The genomes in the IDC's `all_fasta` table are also in a
[GA4GH RefgetStore](https://github.com/refgenie/refget/blob/master/docs/reference/refgetstore-format.md)
at `/cvmfs/idc.galaxyproject.org/refget`: its sequences, 2-bit encoded and
deduplicated across genomes, and their sequence collection digests. The publish
job adds new genomes to it in the same transaction that imports them
(`scripts/refget_store.py sync`). Each genome's alias is its `all_fasta` value,
in the `galaxy_all_fasta` namespace.

Each genome also has
[FHR metadata](https://github.com/FAIR-bioHeaders/FHR-Specification), taken
from the request that built it, or its `genomes.yml` entry for an older genome:

| FHR field | from |
|---|---|
| `genome` | the dbkey |
| `documentation` | the request's `description`, or the `.loc` name |
| `assemblySource` | `UCSC` or `NCBI` |
| `accessionID`, `version` | an NCBI accession and its page; `version` for a GCA_/GCF_ accession |
| `relatedLink` | the UCSC downloads directory, or the URL the FASTA was fetched from |
| `scholarlyArticle` | the request's `doi` |
| `masking` | `soft-masked` when every file holding these sequences has lowercase bases |
| `galaxy.all_fasta` | the `.loc` rows (value, dbkey, name, path) holding these sequences, each with its request and whether it's soft-masked |

The seqcol digest ignores case, so it can't tell soft-masked from unmasked
sequence; that is read from the file when it's added. Every publish brings the
FHR metadata up to date with the requests, and writes it only when it changes. A row
whose file is missing, isn't FASTA or holds no sequences is left out with a
warning in the publish log rather than failing the publish.
The store is optional for publishing: if `gtars` can't be installed on the
Stratum 0 (it ships only `manylinux_2_28` wheels, so it needs glibc 2.28 or
newer) or the sync fails, the publish log says so and the data is published
anyway; the next publish catches the store up.

Anyone with the repository mounted can read it with `refget` or `gtars`, or
serve it as the seqcol API:

```bash
pip install 'refget[seqcolapi]'
refget store alias get -p /cvmfs/idc.galaxyproject.org/refget galaxy_all_fasta hg38canon
refget store serve --path /cvmfs/idc.galaxyproject.org/refget
```

`python scripts/refget_store.py manifest --outdir <dir>`, run where the
repository is mounted, describes the same genomes as a
[RefGenie registry](https://github.com/refgenie/refgenie-registry) store
(`sources.csv`), with the request each one was built from.

## genomes.yml and data_managers.yml

The genomes listed in `genomes.yml` were built by the IDC's earlier pipeline,
which combined that file with the indexers in `data_managers.yml` and ran them
from Jenkins (`.ci/jenkins.sh`). The files are still in the repository and the
[catalog](catalog.md#genomes-in-genomesyml) lists their genomes, but new genomes
and indexes are requested as above.
