"""Synthetic fixtures only. Run from rxrx3 with python -m unittest."""

import io
import tarfile
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from validate import validate

KEY = ("compound-001", 1)
PATH = "embeddings/compound-001/Plate1/embeddings.parquet"
HEADER = "well_id,experiment_name,plate,address\n"
ROW = "compound-001_1_B02,compound-001,1,B02\n"


class ValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.csv = Path(tmp.name) / "metadata.csv"
        self.tar = Path(tmp.name) / "embeddings.tar"
        self.csv.write_text(HEADER + ROW)
        rows = list("BCDEFGHIJKLMNOPQRSTUVWXYZ") + ["AA", "AB", "AC", "AD", "AE"]
        ids = [f"compound-001_1_{r}{c:02}" for r in rows for c in range(2, 48)]
        self.table = pa.table(
            {
                "well_id": ids,
                **{f"feature_{i}": np.ones(1380, dtype="float32") for i in range(128)},
            }
        )

    def archive(self, table, paths=(PATH,)):
        data = io.BytesIO()
        pq.write_table(table, data, write_page_checksum=True)
        with tarfile.open(self.tar, "w") as tar:
            for path in paths:
                member = tarfile.TarInfo(path)
                member.size = data.tell()
                data.seek(0)
                tar.addfile(member, data)
            self.end = tar.offset

    def check(self):
        return validate(self.csv, self.tar, {KEY})

    def test_sparse_metadata(self):
        self.archive(self.table)
        report = self.check()
        self.assertFalse(report["errors"])
        self.assertTrue(report["warnings"])
        self.assertEqual(report["groups"]["compound"]["embedding_only"], 1379)
        self.assertEqual(report["totals"]["matched"], 1)

    def test_bad_csv(self):
        self.archive(self.table)
        for data in (
            ROW + ROW,
            ROW.replace(",B02", ",B03"),
            '"open',
            ROW.replace("_1_", "_01_"),
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.csv.write_text(HEADER + data)
                self.check()

    def test_missing_plate(self):
        self.archive(self.table, ())
        report = self.check()
        self.assertTrue(report["errors"])
        self.assertEqual(report["totals"]["metadata_only"], 1)

    def test_missing_well(self):
        self.archive(self.table.slice(1))
        report = self.check()
        self.assertTrue(report["errors"])
        self.assertEqual(report["totals"]["metadata_only"], 1)

    def test_duplicate_id(self):
        self.archive(
            pa.concat_tables([self.table.slice(0, 1), self.table.slice(0, 1379)])
        )
        self.assertTrue(any("duplicate" in e for e in self.check()["errors"]))

    def test_invalid_features(self):
        for value in (None, float("nan"), float("inf")):
            with self.subTest(value=value):
                col = pa.array([1.0] * 1379 + [value], type=pa.float32())
                self.archive(self.table.set_column(1, "feature_0", col))
                self.assertTrue(self.check()["errors"])
        self.archive(
            pa.table(
                {
                    name: self.table[name]
                    if name == "well_id"
                    else np.zeros(1380, dtype="float32")
                    for name in self.table.column_names
                }
            )
        )
        self.assertTrue(self.check()["errors"])

    def test_schema(self):
        for table in (
            self.table.remove_column(1),
            self.table.set_column(1, "feature_0", pa.array([1.0] * 1380)),
        ):
            with self.assertRaises(ValueError):
                self.archive(table)
                self.check()

    def test_member_paths(self):
        for paths in (
            (PATH, PATH),
            ("../" + PATH,),
            (PATH.replace("Plate1", "Plate2"),),
        ):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                self.archive(self.table, paths)
                self.check()

    def test_corruption(self):
        self.archive(self.table)
        data = self.tar.read_bytes()
        for bad in (
            data[: self.end + 20],
            data + data,
            data[:512] + b"BAD!" + data[516:],
            data[: self.end] + b"X" + data[self.end + 1 :],
        ):
            with self.assertRaises(ValueError):
                self.tar.write_bytes(bad)
                self.check()
