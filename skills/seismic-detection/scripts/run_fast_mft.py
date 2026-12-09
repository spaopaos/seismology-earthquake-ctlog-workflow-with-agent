"""Optional accelerated scan. Use the bundled PALM readers, picks and output formats."""
import argparse
from collections import deque
from concurrent.futures import ProcessPoolExecutor
import io
import multiprocessing as mp
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from obspy import UTCDateTime
import torch
from torch.utils.data import default_convert

import config
import dataset_gpu as ds
import mft_lib_gpu as lib
from template_store import TemplateDataset, read_ftemp
from mess_cuda import Engine


def init_worker(files):
    global phase_data
    # Bundled PALM demeans a view in place. Give it a private window so
    # overlapping picks cannot change subsequent measurements or depend on
    # which worker received a template. Leave the pinned source untouched.
    amplitude = lib.get_s_amp
    lib.get_s_amp = lambda window: amplitude(window.copy())
    torch.set_num_threads(1)
    phase_data = {
        key: [torch.from_numpy(np.load(path, mmap_mode="c"))]
        for key, path in files.items()
    }


def refine(entry, candidates, date, reference):
    name, location, picks = default_convert(entry)
    catalog, phase = io.StringIO(), io.StringIO()
    for relative, cc in candidates:
        origin = reference + relative
        if not date <= origin < date + 86400:
            continue
        if not np.isfinite(cc) or cc > 1.0001:
            raise ValueError(
                f"Invalid CC for {name} at {origin}: {cc}. Check input or rerun with palm."
            )
        rows = lib.cc_pick(relative, picks, phase_data)
        for row in rows:
            row[1:3] = [reference + offset for offset in row[1:3]]
        lib.write_ctlg(origin, cc, name, location, catalog)
        lib.write_pha(origin, cc, name, location, rows, phase)
    return catalog.getvalue(), phase.getvalue()


def scan_day(data, entries, date, reference, mode, workers, catalog, phase):
    if len(data) < lib.min_sta:
        print(f"{date.date}: insufficient stations ({len(data)})", flush=True)
        return 0
    engine = Engine(data, mode)
    pending = deque()

    def drain():
        cat, pha = pending.popleft().result()
        catalog.write(cat)
        phase.write(pha)

    count = 0
    try:
        # Share phase traces through file-backed mappings, avoiding a full copy
        # per spawned worker and the small /dev/shm limit on many systems.
        with TemporaryDirectory(prefix="mess-phase-") as tmp:
            files = {}
            for i, (key, arrays) in enumerate(data.items()):
                path = Path(tmp) / f"{i}.npy"
                np.save(path, arrays[0].numpy())
                files[key] = path
            with ProcessPoolExecutor(
                workers,
                mp_context=mp.get_context("spawn"),
                initializer=init_worker,
                initargs=(files,),
            ) as pool:
                for entry in entries:
                    if len(data.keys() & entry[2].keys()) < lib.min_sta:
                        continue
                    candidates = engine.run([default_convert(entry)])[0]
                    count += 1
                    if candidates:
                        pending.append(
                            pool.submit(refine, entry, candidates, date, reference)
                        )
                    if len(pending) >= 3 * workers:
                        drain()
                    if count % 500 == 0:
                        print(f"{date.date}: scanned {count}", flush=True)
                while pending:
                    drain()
    finally:
        engine.k.close()
    return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in (
        "data_dir",
        "time_range",
        "sta_file",
        "temp_root",
        "temp_pha",
        "out_ctlg",
        "out_pha",
    ):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--gpu_idx", type=int, required=True)
    parser.add_argument("--engine", choices=("fft", "direct"), required=True)
    parser.add_argument("--refine-workers", type=int, default=4)
    args = parser.parse_args()
    if args.refine_workers < 1:
        parser.error("refine-workers must be positive")
    mp.set_start_method("spawn", force=True)
    torch.set_num_threads(1)
    torch.cuda.set_device(args.gpu_idx)
    torch.cuda.set_per_process_memory_fraction(0.60)
    cfg = config.Config()
    stations = cfg.get_sta_dict(args.sta_file)
    if not stations:
        raise ValueError("Empty station table")
    pad = float(getattr(cfg, "data_buffer_sec", 30.0))
    start, end = map(UTCDateTime, args.time_range.split("-"))
    if pad < 0 or start >= end:
        raise ValueError("Invalid buffer or time range")
    db = TemplateDataset(
        read_ftemp(args.temp_pha),
        args.temp_root,
        cfg.max_sta,
        cfg.samp_rate,
        cfg.phase_samp_rate,
        cfg.temp_win_det,
        cfg.temp_win_p,
        cfg.temp_win_s,
        cfg.freq_band,
    )
    print(
        "MESS",
        args.engine,
        torch.cuda.get_device_name(),
        "workers",
        args.refine_workers,
        flush=True,
    )
    targets = [Path(args.out_ctlg), Path(args.out_pha)]
    partial = [p.with_name(p.name + ".partial") for p in targets]
    for p in targets:
        p.parent.mkdir(parents=True, exist_ok=True)
    with partial[0].open("w") as catalog, partial[1].open("w") as phase:
        date = start
        while date < end:
            data = ds.read_data(date, args.data_dir, stations, buffer_seconds=pad)
            n = scan_day(
                data,
                (db[i] for i in range(len(db))),
                date,
                date - pad,
                args.engine,
                args.refine_workers,
                catalog,
                phase,
            )
            print(f"{date.date}: finished {n} templates", flush=True)
            del data
            torch.cuda.empty_cache()
            date += 86400
    for src, dst in zip(partial, targets):
        os.replace(src, dst)


if __name__ == "__main__":
    main()
