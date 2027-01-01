import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from statistics import median
from types import SimpleNamespace
import unittest

import numpy as np
from PIL import Image

from bsm.explore import CELL, ExploreGrid, playable_mask, scan_radius, tint_image
from bsm.render import viewport_image
from bsm.theme import C


def render_timings(grid):
    data = SimpleNamespace(display={2: np.full((1300, 1800, 3), 120, np.uint8)})
    center = (1600, 1200)
    width, height, zoom = 1280, 800, .5
    timings = []
    for index in range(45):
        start = perf_counter()
        grid.mark(1400 + CELL * index, 1200, scan_radius())
        image, x, y = viewport_image(data, center, zoom, width, height)
        tint_image(image, grid.cells, center, zoom, width, height, (x, y), C.EXPLORED)
        timings.append((perf_counter() - start) * 1000)
    return timings[5:]


class ExploreTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.grid = ExploreGrid(self.path / "explored" / "xysg.png")

    def test_disc_capsule_and_teleport(self):
        grid = self.grid
        radius = scan_radius()
        grid.mark(1600, 1600, radius)
        expected = math.pi * (radius / CELL) ** 2
        self.assertAlmostEqual(np.count_nonzero(grid.cells), expected, delta=expected * .08)
        grid.mark(1600, 1600, radius)
        self.assertEqual(grid.version, 1)
        grid.mark_segment((1600, 1600), (1952, 1600), radius)
        self.assertTrue(np.all(grid.cells[110, 100:123]))
        grid.mark_segment((1952, 1600), (4000, 1600), radius)
        self.assertEqual(grid.cells[100, 185], 0)
        self.assertEqual(grid.cells[100, 250], 255)

    def test_persistence_reset_and_corrupt_png(self):
        self.grid.mark(1600, 1600, scan_radius())
        self.assertFalse(self.grid.path.exists())
        self.grid.save()
        reloaded = ExploreGrid(self.grid.path)
        np.testing.assert_array_equal(reloaded.cells, self.grid.cells)
        reloaded.reset()
        reloaded.save()
        self.assertFalse(ExploreGrid(self.grid.path).cells.any())
        self.grid.path.write_bytes(b"bad png")
        with self.assertLogs(level="WARNING"):
            self.assertFalse(ExploreGrid(self.grid.path).cells.any())

    def test_fraction_counts_intersection(self):
        points = [SimpleNamespace(x=1600, y=1600), SimpleNamespace(x=4000, y=4000)]
        mask = playable_mask(points)
        self.grid.mark(1600, 1600, scan_radius() * 1.2)
        self.grid.mark(6000, 6000, scan_radius() * 1.2)
        self.assertEqual(self.grid.fraction(mask), .5)
        self.assertIsNone(self.grid.fraction(playable_mask([])))

    def test_mark_and_render_performance(self):
        self.assertLess(median(render_timings(self.grid)), 15)


class ScanMetersTests(unittest.TestCase):
    def test_radius_follows_meters_per_region(self):
        from bsm.render import METERS_PER_PIXEL
        for region, mpp in METERS_PER_PIXEL.items():
            self.assertAlmostEqual(scan_radius(region) * mpp, 100)
            self.assertAlmostEqual(scan_radius(region, 50) * mpp, 50)
            self.assertAlmostEqual(scan_radius(region, 9999) * mpp, 1000)
            self.assertAlmostEqual(scan_radius(region, 1) * mpp, 5)
