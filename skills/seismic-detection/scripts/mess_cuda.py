"""CUDA MESS correlation and peak processing for the bundled PALM interface."""
import ctypes as C
import sys
from pathlib import Path
import numpy as np
import torch
import mft_lib_gpu as lib

B = Path(__file__).resolve().parent

ptr = C.c_void_p


def ck(x):
    if x:
        raise RuntimeError("CUDA error " + str(x))


class Kernels:
    def __init__(self):
        torch.cuda.init()
        torch.empty(1, device="cuda")
        self.c = C.CDLL("libcuda.so.1")
        major = torch.version.cuda.split(".")[0]
        soname = "libnvrtc.so." + major
        candidates = [
            str(Path(sys.prefix) / "lib" / soname),
            str(
                Path(torch.__file__).resolve().parents[1]
                / "nvidia/cuda_nvrtc/lib"
                / soname
            ),
            soname,
        ]
        for path in candidates:
            try:
                nv = C.CDLL(path)
                break
            except OSError:
                pass
        else:
            raise RuntimeError(
                f"Cannot load {soname}. Use the palm engine or expose matching NVRTC."
            )

        prog = ptr()
        ck(
            nv.nvrtcCreateProgram(
                C.byref(prog),
                (B / "mess_peaks.cu").read_bytes(),
                b"mess_peaks.cu",
                0,
                None,
                None,
            )
        )
        arch = "".join(map(str, torch.cuda.get_device_capability()))
        opt = [
            ("--gpu-architecture=compute_" + arch).encode(),
            b"--std=c++14",
            f"-DMIN_STA={int(lib.min_sta)}".encode(),
            f"-DTRIGGER={float(lib.trig_thres):.17g}".encode(),
        ]
        rc = nv.nvrtcCompileProgram(prog, len(opt), (C.c_char_p * len(opt))(*opt))
        n = C.c_size_t()
        nv.nvrtcGetProgramLogSize(prog, C.byref(n))
        s = C.create_string_buffer(n.value)
        nv.nvrtcGetProgramLog(prog, s)
        if rc:
            raise RuntimeError(s.value)
        ck(nv.nvrtcGetPTXSize(prog, C.byref(n)))
        s = C.create_string_buffer(n.value)
        ck(nv.nvrtcGetPTX(prog, s))
        nv.nvrtcDestroyProgram(C.byref(prog))
        self.mod = ptr()
        ck(self.c.cuModuleLoadData(C.byref(self.mod), s))
        self.f = {}

    def close(self):
        if self.mod:
            ck(self.c.cuModuleUnload(self.mod))
            self.mod = None

    def __call__(self, name, gx, gy, block, *args):
        if name not in self.f:
            f = ptr()
            ck(self.c.cuModuleGetFunction(C.byref(f), self.mod, name.encode()))
            self.f[name] = f
        vals = [
            ptr(x.data_ptr()) if torch.is_tensor(x) else C.c_int(int(x)) for x in args
        ]
        pv = (ptr * len(vals))(*(C.addressof(x) for x in vals))
        ck(
            self.c.cuLaunchKernel(
                self.f[name],
                int(gx),
                int(gy),
                1,
                block,
                1,
                1,
                0,
                ptr(torch.cuda.current_stream().cuda_stream),
                pv,
                None,
            )
        )


def empty(shape, dtype=torch.float32):
    return torch.empty(shape, device="cuda", dtype=dtype)


def tensor(a, dtype=torch.int32):
    return torch.as_tensor(a, device="cuda", dtype=dtype)


class Engine:
    """Reuse one day of spectra. Keep data alive until the final synchronized run returns."""

    def __init__(self, data, mode="direct"):
        if mode not in ("fft", "direct"):
            raise ValueError(mode)
        if (
            lib.expand_len,
            lib.det_gap,
            lib.samp_rate,
            sum(lib.temp_win_det_phase) / lib.phase_samp_rate,
        ) != (50, 250, 50, 10):
            raise ValueError(
                "Accelerated MESS requires 50 Hz, 10 s templates, 1 s expansion and 5 s gap. Use palm for other settings."
            )
        if not (0 < lib.trig_thres < 1 and lib.min_sta >= 1):
            raise ValueError("Invalid trigger or station count")
        self.data = data
        self.mode = mode
        self.k = Kernels()
        self.m = next(iter(data.values()))[1].shape[-1]
        self.n = self.m - 499
        # Raw pointers below refer to contiguous float32 CUDA rows on this device.
        for st, (_, v, norm) in data.items():
            for a, length in ((v, self.m), (norm, self.n)):
                if (
                    a.device != torch.device("cuda", torch.cuda.current_device())
                    or a.dtype != torch.float32
                    or not a.is_contiguous()
                    or tuple(a.shape) != (3, length)
                    or length < 1
                ):
                    raise ValueError(
                        f"Unexpected PALM array at {st}: {a.shape}, {a.dtype}, {a.device}"
                    )
            if not torch.isfinite(v).all():
                raise ValueError(f"Nonfinite waveform at {st}")
        if mode == "fft":
            self.L = 2048
            self.hop = self.L - 499
            self.blocks = (self.n + self.hop - 1) // self.hop
            self.spec = {}
            for st, (_, v, _) in data.items():
                x = torch.nn.functional.pad(v, (0, self.blocks * self.hop - self.n))
                self.spec[st] = torch.fft.rfft(
                    x.unfold(-1, self.L, self.hop).contiguous()
                )

    def run(self, entries):
        n, m, k = self.n, self.m, self.k
        rows = []
        starts = [0]
        for _, _, picks in entries:
            rows.extend((st, *picks[st]) for st in picks if st in self.data)
            starts.append(len(rows))
        R = len(rows)
        E = len(entries)
        if not R:
            return [[] for _ in entries]
        off = tensor([r[3][0] for r in rows])
        starts = tensor(starts)
        nt = tensor(np.stack([r[2][0].numpy() for r in rows]), torch.float32)
        if nt.shape != (R, 3):
            raise ValueError("Expected three template norms")
        norm = tensor(
            [self.data[r[0]][2][j].data_ptr() for r in rows for j in range(3)],
            torch.int64,
        )
        tmp = tensor(np.stack([r[1][0].numpy() for r in rows]), torch.float32)
        if tmp.shape != (R, 3, 500):
            raise ValueError("Expected three 500-sample components")
        cc = empty((R, n))
        nb = (n + 255) // 256
        flag = empty((R, nb), torch.int32)
        padded = 0
        if self.mode == "fft":
            spec = tensor(
                [self.spec[r[0]][j].data_ptr() for r in rows for j in range(3)],
                torch.int64,
            )
            padded = self.blocks * self.L
        for ch in range(3):
            if self.mode == "direct":
                x = torch.stack([self.data[r[0]][1][ch] for r in rows])
                raw = torch.nn.functional.conv1d(
                    x[None], tmp[:, ch, None, :].contiguous(), groups=R
                )[0]
                del x
            elif self.mode == "fft":
                bins = self.L // 2 + 1
                X = empty((R, self.blocks, bins), torch.complex64)
                T = torch.fft.rfft(tmp[:, ch].contiguous(), n=self.L)
                k(
                    "mulspec",
                    (self.blocks * bins + 255) // 256,
                    R,
                    256,
                    spec,
                    T,
                    X,
                    bins,
                    self.blocks,
                    ch,
                )
                raw = torch.fft.irfft(X, n=self.L)
                del X
            k("normadd", nb, R, 256, cc, raw, norm, nt, n, ch, flag, padded)
            del raw
        active = empty(R, torch.int32)
        k("expand", R, 1, 32, cc, flag, n, active)
        stack = empty((E, m), torch.float64)
        mb = (m + 255) // 256
        flags = empty((E, mb), torch.int32)
        k("stackcc", mb, E, 256, cc, active, off, starts, n, m, stack, flags)
        cap = (m + 299) // 300
        out = empty((E, cap, 2), torch.float64)
        counts = empty(E, torch.int32)
        k("detect", E, 1, 32, stack, flags, m, cap, out, counts)
        counts = counts.cpu().tolist()
        v = out[:, : max(counts)].cpu().numpy()
        return [x[:i].tolist() for x, i in zip(v, counts)]
