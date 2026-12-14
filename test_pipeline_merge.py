import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from rdflib import Graph, URIRef
from rdflib.namespace import RDF
import xarray as xr

sys.path.insert(0, str(Path(__file__).parent / "code"))

from config import SOSA, get_dataset_uri
from netcdf_reader import NetCDFReader
from pipeline import ClimateKGPipeline


def observation(grid_index, timestamp, latitude=None):
    lat_idx, lon_idx = grid_index
    return {
        "grid_index": grid_index,
        "lat": float(90 - lat_idx) if latitude is None else latitude,
        "lon": float(lon_idx),
        "timestamp": timestamp,
        "value": float(lat_idx + lon_idx),
    }


def merge_streams(streams):
    group_iterators = {
        variable_code: ClimateKGPipeline._iter_location_groups(
            iter(observations),
            variable_code
        )
        for variable_code, observations in streams.items()
    }
    return list(ClimateKGPipeline._merge_location_groups(group_iterators))


class LocationMergeTests(unittest.TestCase):
    def test_reader_yields_grid_indices_in_traversal_order(self):
        reader = NetCDFReader.__new__(NetCDFReader)
        reader.variable_code = "hu"
        reader.data_var = "value"
        reader.dataset = xr.Dataset(
            {
                "value": (
                    ("time", "latitude", "longitude"),
                    np.arange(8, dtype=float).reshape((2, 2, 2)),
                )
            },
            coords={
                "time": np.array(["2020-01-01", "2020-01-02"], dtype="datetime64[D]"),
                "latitude": [60.0, 50.0],
                "longitude": [0.0, 1.0],
            },
        )

        previous_disable = logging.root.manager.disable
        logging.disable(logging.CRITICAL)
        try:
            observations = list(reader.extract_observations(2020, 2020, spatial_sample=1))
        finally:
            logging.disable(previous_disable)

        self.assertEqual(
            [item["grid_index"] for item in observations],
            [(0, 0), (0, 0), (0, 1), (0, 1), (1, 0), (1, 0), (1, 1), (1, 1)],
        )

    def test_merges_locations_missing_from_first_stream(self):
        merged = merge_streams({
            "first": [
                observation((0, 0), "t1"),
                observation((0, 2), "t1"),
            ],
            "second": [
                observation((0, 0), "t1"),
                observation((0, 1), "t1"),
                observation((0, 2), "t1"),
            ],
        })

        self.assertEqual([key for key, _ in merged], [(0, 0), (0, 1), (0, 2)])
        self.assertEqual(set(merged[1][1]), {"second"})

    def test_preserves_different_timestamp_counts_per_location(self):
        first = [
            observation((0, 0), "t1"),
            observation((0, 0), "t2"),
            observation((0, 1), "t1"),
        ]
        second = [
            observation((0, 0), "t1"),
            observation((0, 1), "t1"),
            observation((0, 1), "t2"),
        ]

        merged = merge_streams({"first": first, "second": second})

        self.assertEqual(
            [
                observation["timestamp"]
                for _, groups in merged
                for observation in groups.get("first", [])
            ],
            ["t1", "t2", "t1"],
        )
        self.assertEqual(
            [
                observation["timestamp"]
                for _, groups in merged
                for observation in groups.get("second", [])
            ],
            ["t1", "t1", "t2"],
        )

    def test_uses_grid_indices_with_descending_latitudes(self):
        merged = merge_streams({
            "first": [
                observation((0, 0), "t1", latitude=60.0),
                observation((1, 0), "t1", latitude=50.0),
            ],
            "second": [
                observation((0, 0), "t1", latitude=60.0),
                observation((1, 0), "t1", latitude=50.0),
            ],
        })

        self.assertEqual([key for key, _ in merged], [(0, 0), (1, 0)])

    def test_rejects_out_of_order_stream(self):
        with self.assertRaisesRegex(ValueError, "first observations are out of grid order"):
            merge_streams({
                "first": [
                    observation((0, 1), "t1"),
                    observation((0, 0), "t1"),
                ],
                "second": [],
            })

    def test_rejects_different_sampled_grid_order(self):
        reference = (np.array([60.0, 50.0]), np.array([0.0, 5.0]))
        candidate = (np.array([50.0, 60.0]), np.array([0.0, 5.0]))

        with self.assertRaisesRegex(ValueError, "latitude coordinates or order"):
            ClimateKGPipeline._validate_sampled_grid(
                reference,
                candidate,
                "first",
                "second",
            )

    def test_pipeline_writes_all_timestamps_from_each_location_group(self):
        streams = {
            "hu": [
                observation((0, 0), "2020-01-01T00:00:00"),
                observation((0, 1), "2020-01-01T00:00:00"),
            ],
            "pp": [
                observation((0, 0), "2020-01-01T00:00:00"),
                observation((0, 0), "2020-01-02T00:00:00"),
                observation((0, 1), "2020-01-01T00:00:00"),
            ],
        }

        class FakeReader:
            def __init__(self, variable_code):
                self.variable_code = variable_code

            def sample_spatial_grid(self, every_n):
                return np.array([90.0]), np.array([0.0, 1.0])

            def extract_observations(self, **kwargs):
                return iter(streams[self.variable_code])

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as output_dir:
            with patch("pipeline.NetCDFReader", FakeReader), \
                    patch("pipeline.OUTPUT_DIR", Path(output_dir)), \
                patch("pipeline.VALIDATE_WITH_RAPPER", False), \
                patch("pipeline.CHUNK_SIZE", 2):
                pipeline = ClimateKGPipeline(
                    variables=["hu", "pp"],
                    start_year=2020,
                    end_year=2020,
                    spatial_sample=1,
                )
                previous_disable = logging.root.manager.disable
                logging.disable(logging.CRITICAL)
                try:
                    output_paths = pipeline.process_merged_batch(2020, 2020)
                finally:
                    logging.disable(previous_disable)

            self.assertEqual(len(output_paths), 2)
            graph = Graph()
            for output_path in output_paths:
                graph.parse(output_path, format="turtle")
            collection = URIRef(get_dataset_uri(2020, 2020))
            observations = set(graph.subjects(RDF.type, SOSA.Observation))

            self.assertEqual(len(observations), 5)
            self.assertEqual(len(list(graph.objects(collection, SOSA.hasMember))), 5)


if __name__ == "__main__":
    unittest.main()
