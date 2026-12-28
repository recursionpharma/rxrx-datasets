"""Validate the original RxRx3 CSV and embedding tar locally, one plate at a time."""

import argparse
import csv
import json
import sys
import tarfile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

GRID = {
    f"{row}{col:02}"
    for row in list("BCDEFGHIJKLMNOPQRSTUVWXYZ") + ["AA", "AB", "AC", "AD", "AE"]
    for col in range(2, 48)
}
FEATURES = [f"feature_{i}" for i in range(128)]
PLATES = {(f"gene-{i:03}", p) for i in range(1, 177) for p in range(1, 10)} | {
    (f"compound-{i:03}", p)
    for i, count in enumerate((48, 16, 48, 48), 1)
    for p in range(1, count + 1)
}


def read_metadata(path, expected):
    plates = {key: set() for key in expected}
    with open(path, encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        header = next(rows, [])
        if len(set(header)) != len(header):
            raise ValueError("Duplicate metadata columns")
        fields = ("well_id", "experiment_name", "plate", "address")
        indices = [header.index(field) for field in fields]
        for row in rows:
            location = f"CSV line {rows.line_num}"
            if len(row) != len(header):
                raise ValueError(f"{location}: wrong field count")
            well, experiment, plate, address = (row[i] for i in indices)
            key = (experiment, int(plate))
            if key not in plates or plate != str(key[1]) or address not in GRID:
                raise ValueError(f"{location}: invalid plate or address")
            if well != f"{experiment}_{plate}_{address}":
                raise ValueError(f"{location}: inconsistent well_id")
            if address in plates[key]:
                raise ValueError(f"{location}: duplicate well_id {well}")
            plates[key].add(sys.intern(address))
    return plates


def read_plate(source, key, errors):
    experiment, plate = key
    prefix = f"{experiment}_{plate}_"
    if source.read(4) != b"PAR1":
        raise ValueError("Invalid Parquet header")
    source.seek(0)
    parquet = pq.ParquetFile(source, page_checksum_verification=True)
    schema = parquet.schema_arrow
    if sorted(schema.names) != sorted(["well_id", *FEATURES]):
        raise ValueError("Expected well_id and feature_0 through feature_127")
    if not all(pa.types.is_float32(schema.field(f).type) for f in FEATURES):
        raise ValueError("Expected float32 features")
    if parquet.metadata.num_rows > len(GRID):
        raise ValueError("More rows than interior wells")
    table = parquet.read(use_threads=False)
    ids = table["well_id"].to_pylist()
    if any(not isinstance(w, str) or not w.startswith(prefix) for w in ids):
        raise ValueError("Null or misplaced well_id")
    addresses = {w[len(prefix) :] for w in ids}
    if len(addresses) != len(ids):
        errors.append(f"{prefix} duplicate embedding ID")
    if addresses != GRID:
        errors.append(
            f"{prefix} grid mismatch: {len(GRID - addresses)} missing, "
            f"{len(addresses - GRID)} outside"
        )
    matrix = np.column_stack([table[f].to_numpy() for f in FEATURES])
    if not np.isfinite(matrix).all():
        errors.append(f"{prefix} null or non-finite features")
    if (matrix == 0).all(axis=1).any():
        errors.append(f"{prefix} all-zero vector")
    return addresses


def validate(metadata_path, archive_path, expected=PLATES):
    try:
        return _validate(metadata_path, archive_path, expected)
    except (csv.Error, tarfile.TarError, pa.ArrowException, EOFError) as exc:
        raise ValueError(str(exc)) from exc


def _validate(metadata_path, archive_path, expected):
    metadata = read_metadata(metadata_path, expected)
    if not metadata:
        raise ValueError("No expected plates")
    paths = {f"embeddings/{e}/Plate{p}/embeddings.parquet": (e, p) for e, p in metadata}
    errors, warnings, plates = [], [], []
    seen = set()
    end = 0
    with tarfile.open(archive_path, "r:") as archive:
        for member in archive:
            end = archive.offset
            if member.isdir():
                continue
            key = paths.get(member.name)
            if not member.isfile() or key is None or member.size > 64 * 1024**2:
                raise ValueError(f"Unexpected archive member: {member.name}")
            if key in seen:
                raise ValueError(f"Duplicate archive member: {member.name}")
            seen.add(key)
            try:
                with archive.extractfile(member) as source:
                    embedded = read_plate(source, key, errors)
            except (ValueError, OSError, pa.ArrowException) as exc:
                raise ValueError(f"{member.name}: {exc}") from exc
            annotated = metadata[key]
            if not annotated or annotated - embedded:
                errors.append(f"{key}: empty metadata plate or missing embeddings")
            plates.append(
                {
                    "experiment": key[0],
                    "plate": key[1],
                    "metadata": len(annotated),
                    "embeddings": len(embedded),
                    "matched": len(annotated & embedded),
                    "metadata_only": len(annotated - embedded),
                    "embedding_only": len(embedded - annotated),
                }
            )
        # tarfile can silently stop at a damaged header after a valid member.
        archive.fileobj.seek(end)
        if archive.fileobj.read(1024) != bytes(1024):
            raise ValueError("Invalid tar header or missing end markers")
        while chunk := archive.fileobj.read(65536):
            if any(chunk) or len(chunk) % 512:
                raise ValueError("Unexpected data after tar end markers")
    for key in sorted(metadata.keys() - seen):
        count = len(metadata[key])
        plates.append(
            {
                "experiment": key[0],
                "plate": key[1],
                "metadata": count,
                "embeddings": 0,
                "matched": 0,
                "metadata_only": count,
                "embedding_only": 0,
            }
        )
        errors.append(f"{key}: missing embedding plate")
    plates.sort(key=lambda row: (row["experiment"], row["plate"]))

    def summarize(rows):
        fields = (
            "metadata",
            "embeddings",
            "matched",
            "metadata_only",
            "embedding_only",
        )
        return {field: sum(row[field] for row in rows) for field in fields}

    totals = summarize(plates)
    groups = {
        group: summarize([p for p in plates if p["experiment"].startswith(group + "-")])
        for group in ("compound", "gene")
    }
    if totals["embedding_only"]:
        warnings.append(f"{totals['embedding_only']} embeddings without metadata")
    return {
        "errors": errors,
        "warnings": warnings,
        "totals": totals,
        "groups": groups,
        "plates": plates,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("metadata")
    parser.add_argument("archive")
    parser.add_argument(
        "--csv", help="Create a new per-plate CSV without overwriting an existing file"
    )
    args = parser.parse_args()
    try:
        report = validate(args.metadata, args.archive)
        if args.csv and report["plates"]:
            with open(args.csv, "x", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=report["plates"][0])
                writer.writeheader()
                writer.writerows(report["plates"])
    except (
        ValueError,
        OSError,
        csv.Error,
        tarfile.TarError,
        pa.ArrowException,
        EOFError,
    ) as exc:
        print(json.dumps({"errors": [str(exc)]}))
        return 2
    print(json.dumps(report))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    sys.exit(main())
