"""Compare the optional CUDA engine with bundled PALM. No regional data required."""
import io
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PALM = ROOT / "knowledge/repos/PALM"
sys.path[:0] = [
    str(ROOT / "skills/seismic-detection/scripts"),
    str(PALM / "MFT_src"),
    str(PALM / "PAL_src"),
]
os.environ.setdefault("PALM_MFT_CONFIG", "config_mess")
try:
    import torch
except ImportError:
    torch = None


@unittest.skipUnless(torch is not None and torch.cuda.is_available(), "requires CUDA")
class TestAcceleratedMESS(unittest.TestCase):
    def test_threshold_ties_and_suppression(self):
        import numpy as np
        import mft_lib_gpu as lib
        from mess_cuda import Kernels

        a = np.zeros(1024, dtype=np.float64)
        a[1] = lib.trig_thres
        a[[255, 258]] = 0.7
        a[554] = 0.9  # within the first crossing's exclusion interval
        a[555] = 0.8
        a[-1] = 0.65
        flags = (a.reshape(-1, 256).max(axis=1) > lib.trig_thres).astype("i")
        out = torch.empty((4, 2), device="cuda", dtype=torch.float64)
        count = torch.empty(1, device="cuda", dtype=torch.int32)
        kernel = Kernels()
        try:
            kernel(
                "detect",
                1,
                1,
                32,
                torch.tensor(a, device="cuda"),
                torch.tensor(flags, device="cuda"),
                len(a),
                4,
                out,
                count,
            )
            np.testing.assert_array_equal(
                out[: count.item()].cpu().numpy(), lib.det_cc_stack(a)
            )
        finally:
            kernel.close()

    def test_reference_and_ordered_refinement(self):
        import numpy as np
        from obspy import UTCDateTime
        from torch.utils.data import default_convert
        import mft_lib_gpu as lib
        from mess_cuda import Engine
        from run_fast_mft import scan_day

        rng = np.random.default_rng(2817)
        data, picks = {}, {}
        date = UTCDateTime(2020, 1, 1)
        for i in range(4):
            key = f"XX.S{i}"
            x = rng.standard_normal((3, 6203)).astype("f")
            phase = rng.standard_normal((3, 12406)).astype("f")
            wave = rng.standard_normal((3, 500)).astype("f")
            # Cross an overlap-save boundary, exercise opposite origin shifts
            # and the truncated search at the end of the trace.
            offset = i - 2
            for pos in (1549, 3100, 5698):
                j = pos - offset
                x[:, j : j + 500] = wave
            x[:, :600] = 0
            cumulative = np.pad(
                np.cumsum(x.astype(float) ** 2, axis=1), ((0, 0), (1, 0))
            )
            norm = np.sqrt(cumulative[:, 500:] - cumulative[:, :-500]).astype("f")
            data[key] = [
                torch.from_numpy(phase),
                torch.tensor(x, device="cuda"),
                torch.tensor(norm, device="cuda"),
            ]
            windows = [
                wave,
                phase[:, 3248:3448],
                phase[:, 3548:3848],
                phase[:, 3198:4198],
            ]
            picks[key] = [
                windows,
                [np.linalg.norm(w, axis=1) for w in windows],
                [offset, 200, 500],
            ]
        entry = ("00000000000001", [date, 1.0, 2.0, 3.0, 1.0], picks)
        converted = default_convert(entry)
        reference = lib.mft_det(converted[2], data)
        self.assertEqual(len(reference), 3)
        for mode in ("direct", "fft"):
            engine = Engine(data, mode)
            try:
                result = engine.run([converted, converted])
                for row in result:
                    np.testing.assert_allclose(row, reference, atol=3e-6, rtol=0)
                self.assertEqual(
                    engine.run([[None, None, dict(list(converted[2].items())[:3])]]),
                    [[]],
                )
            finally:
                engine.k.close()
        c, p = io.StringIO(), io.StringIO()
        second = ("00000000000002", entry[1], picks)
        self.assertEqual(scan_day(data, [entry, second], date, date, "fft", 2, c, p), 2)
        self.assertEqual(
            [line.split(",")[0] for line in c.getvalue().splitlines()],
            [entry[0]] * 3 + [second[0]] * 3,
        )
        self.assertIn("XX.S0,", p.getvalue())
        # Force both identical templates through one worker as well.
        # A shared in-place amplitude update would make subsequent picks drift.
        c1, p1 = io.StringIO(), io.StringIO()
        scan_day(data, [entry, second], date, date, "fft", 1, c1, p1)
        self.assertEqual(p1.getvalue(), p.getvalue())
        stations = [
            line for line in p1.getvalue().splitlines() if line.startswith("XX.")
        ]
        mid = len(stations) // 2
        self.assertEqual(stations[:mid], stations[mid:])


if __name__ == "__main__":
    unittest.main()
