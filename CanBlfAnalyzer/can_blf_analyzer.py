#!/usr/bin/env python3
"""
can_blf_analyzer.py - prosta analiza logow CAN w formacie Vector BLF.

Co robi:
  - podsumowanie pliku: czas trwania, liczba ramek, ramki bledow / RTR / CAN FD,
    liczba ramek i szacowane obciazenie magistrali per kanal,
  - tabela per ID: liczba ramek, DLC, okres (sredni/min/max), jitter,
    nazwa komunikatu z DBC (jesli podano --dbc),
  - z --dbc: statystyki sygnalow (min / max / srednia / ostatnia wartosc),
  - eksport do CSV: surowe ramki (--csv) lub zdekodowane sygnaly (--csv-signals).

Obciazenie magistrali liczone jest w przyblizeniu (bez bit-stuffingu, dla CAN FD
cala ramka liczona z predkoscia --bitrate), wiec traktuj je orientacyjnie.

Przyklady:
    python can_blf_analyzer.py log.blf
    python can_blf_analyzer.py log.blf --dbc car.dbc --signals
    python can_blf_analyzer.py log.blf --channel 1 --id 0x100 0x1A0
    python can_blf_analyzer.py log.blf --csv ramki.csv
    python can_blf_analyzer.py log.blf --dbc car.dbc --csv-signals sygnaly.csv
    python can_blf_analyzer.py *.blf --bitrate 1000000 --sort id
"""

from __future__ import annotations

import argparse
import csv
import glob
import math
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

try:
    import can
except ImportError:
    sys.exit("Brak biblioteki python-can. Zainstaluj: pip install -r requirements.txt")


# ---------------------------------------------------------------------------
# Struktury pomocnicze
# ---------------------------------------------------------------------------

@dataclass
class IdStats:
    channel: object
    arb_id: int
    extended: bool
    count: int = 0
    dlcs: set = field(default_factory=set)
    first_t: float | None = None
    last_t: float | None = None
    min_dt: float = math.inf
    max_dt: float = 0.0
    sum_dt: float = 0.0
    sum_dt2: float = 0.0
    n_dt: int = 0
    last_data: bytes = b""

    def add(self, t: float, dlc: int, data: bytes) -> None:
        if self.last_t is not None:
            dt = t - self.last_t
            self.min_dt = min(self.min_dt, dt)
            self.max_dt = max(self.max_dt, dt)
            self.sum_dt += dt
            self.sum_dt2 += dt * dt
            self.n_dt += 1
        else:
            self.first_t = t
        self.last_t = t
        self.count += 1
        self.dlcs.add(dlc)
        self.last_data = data

    @property
    def mean_dt(self) -> float | None:
        return self.sum_dt / self.n_dt if self.n_dt else None

    @property
    def std_dt(self) -> float | None:
        if self.n_dt < 2:
            return None
        m = self.sum_dt / self.n_dt
        return math.sqrt(max(self.sum_dt2 / self.n_dt - m * m, 0.0))


@dataclass
class SigStats:
    unit: str = ""
    count: int = 0
    vmin: float = math.inf
    vmax: float = -math.inf
    vsum: float = 0.0
    last: object = None

    def add(self, v) -> None:
        self.last = v
        self.count += 1
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return  # wartosci tekstowe (choices) - tylko "ostatnia"
        self.vmin = min(self.vmin, fv)
        self.vmax = max(self.vmax, fv)
        self.vsum += fv


def frame_bits(msg: "can.Message") -> int:
    """Przyblizona liczba bitow ramki na magistrali (bez bit-stuffingu)."""
    n_data = 0 if msg.is_remote_frame else len(msg.data)
    if msg.is_fd:
        crc = 17 if n_data <= 16 else 21
        overhead = (67 if msg.is_extended_id else 47) + crc - 15 + 4
        return overhead + 8 * n_data
    return (67 if msg.is_extended_id else 47) + 8 * n_data


def fmt_id(arb_id: int, ext: bool) -> str:
    return f"0x{arb_id:08X}" if ext else f"0x{arb_id:03X}"


def fmt_ms(v: float | None) -> str:
    if v is None or v == math.inf:
        return "-"
    return f"{v * 1000:.2f}"


# ---------------------------------------------------------------------------
# Analiza
# ---------------------------------------------------------------------------

def load_dbc(paths: list[str]):
    if not paths:
        return None
    try:
        import cantools
    except ImportError:
        sys.exit("Do --dbc potrzebny jest cantools: pip install -r requirements.txt")
    db = cantools.database.Database()
    for p in paths:
        db.add_dbc_file(p)
    return db


def analyze(path: Path, args, db, raw_writer, sig_writer) -> None:
    id_filter = set(args.id) if args.id else None
    ch_filter = set(args.channel) if args.channel else None

    stats: dict[tuple, IdStats] = {}
    sig_stats: dict[tuple, SigStats] = defaultdict(SigStats)
    ch_count: dict[object, int] = defaultdict(int)
    ch_bits: dict[object, int] = defaultdict(int)
    n_total = n_err = n_rtr = n_fd = n_decode_err = 0
    t_first = t_last = None

    with can.BLFReader(str(path)) as reader:
        for msg in reader:
            t = msg.timestamp
            if t_first is None:
                t_first = t
            t_last = t

            if ch_filter is not None and msg.channel not in ch_filter:
                continue
            if msg.is_error_frame:
                n_err += 1
                continue
            if id_filter is not None and msg.arbitration_id not in id_filter:
                continue

            n_total += 1
            n_rtr += msg.is_remote_frame
            n_fd += msg.is_fd
            ch_count[msg.channel] += 1
            ch_bits[msg.channel] += frame_bits(msg)

            key = (msg.channel, msg.arbitration_id, msg.is_extended_id)
            st = stats.get(key)
            if st is None:
                st = stats[key] = IdStats(msg.channel, msg.arbitration_id, msg.is_extended_id)
            data = bytes(msg.data)
            st.add(t, msg.dlc, data)

            if raw_writer is not None:
                raw_writer.writerow([
                    path.name, f"{t - t_first:.6f}", msg.channel,
                    fmt_id(msg.arbitration_id, msg.is_extended_id),
                    msg.dlc, "FD" if msg.is_fd else ("RTR" if msg.is_remote_frame else ""),
                    data.hex(" ").upper(),
                ])

            if db is not None and not msg.is_remote_frame:
                try:
                    dbmsg = db.get_message_by_frame_id(msg.arbitration_id)
                except KeyError:
                    continue
                try:
                    decoded = dbmsg.decode(data, decode_choices=True, allow_truncated=True)
                except Exception:
                    n_decode_err += 1
                    continue
                for sname, val in decoded.items():
                    ss = sig_stats[(msg.channel, dbmsg.name, sname)]
                    if not ss.unit:
                        sig = dbmsg.get_signal_by_name(sname)
                        ss.unit = sig.unit or ""
                    ss.add(val)
                    if sig_writer is not None:
                        sig_writer.writerow([
                            path.name, f"{t - t_first:.6f}", msg.channel,
                            dbmsg.name, sname, val, ss.unit,
                        ])

    # --- raport ---------------------------------------------------------
    print("=" * 100)
    print(f"Plik: {path}")
    if t_first is None:
        print("  (plik nie zawiera ramek)")
        return
    duration = t_last - t_first
    print(f"  Czas trwania : {duration:.3f} s")
    print(f"  Ramki        : {n_total}  (RTR: {n_rtr}, CAN FD: {n_fd}, ramki bledow: {n_err})")
    if n_decode_err:
        print(f"  Bledy dekodowania DBC: {n_decode_err}")
    print(f"  Unikalne ID  : {len(stats)}")

    print("\n  Kanaly:")
    print(f"    {'kanal':>6} {'ramek':>10} {'ramek/s':>10} {'obciazenie':>11}")
    for ch in sorted(ch_count, key=str):
        rate = ch_count[ch] / duration if duration > 0 else 0
        load = ch_bits[ch] / duration / args.bitrate * 100 if duration > 0 else 0
        print(f"    {str(ch):>6} {ch_count[ch]:>10} {rate:>10.1f} {load:>10.1f}%")

    rows = list(stats.values())
    if args.sort == "id":
        rows.sort(key=lambda s: (str(s.channel), s.arb_id))
    elif args.sort == "period":
        rows.sort(key=lambda s: (s.mean_dt is None, s.mean_dt or 0))
    else:
        rows.sort(key=lambda s: -s.count)
    if args.top:
        rows = rows[: args.top]

    print(f"\n  Komunikaty (czasy w ms, sortowanie: {args.sort}):")
    hdr = (f"    {'kan':>3} {'ID':>10} {'nazwa':<24} {'ramek':>8} {'DLC':>5} "
           f"{'okres':>9} {'min':>9} {'max':>9} {'jitter':>8}  ostatnie dane")
    print(hdr)
    print("    " + "-" * (len(hdr) - 4))
    for s in rows:
        name = ""
        if db is not None:
            try:
                name = db.get_message_by_frame_id(s.arb_id).name
            except KeyError:
                pass
        dlc = ",".join(str(d) for d in sorted(s.dlcs))
        print(f"    {str(s.channel):>3} {fmt_id(s.arb_id, s.extended):>10} {name[:24]:<24} "
              f"{s.count:>8} {dlc:>5} {fmt_ms(s.mean_dt):>9} {fmt_ms(s.min_dt):>9} "
              f"{fmt_ms(s.max_dt if s.n_dt else None):>9} {fmt_ms(s.std_dt):>8}  "
              f"{s.last_data.hex(' ').upper()}")

    if args.signals and sig_stats:
        print("\n  Sygnaly (DBC):")
        print(f"    {'kan':>3} {'komunikat':<24} {'sygnal':<28} {'min':>12} {'max':>12} "
              f"{'srednia':>12} {'ostatnia':>14}  jedn.")
        for (ch, mname, sname), ss in sorted(sig_stats.items(), key=lambda kv: (str(kv[0][0]), kv[0][1], kv[0][2])):
            numeric = ss.vmin != math.inf
            vmin = f"{ss.vmin:.4g}" if numeric else "-"
            vmax = f"{ss.vmax:.4g}" if numeric else "-"
            mean = f"{ss.vsum / ss.count:.4g}" if numeric else "-"
            last = ss.last if not isinstance(ss.last, float) else f"{ss.last:.4g}"
            print(f"    {str(ch):>3} {mname[:24]:<24} {sname[:28]:<28} {vmin:>12} {vmax:>12} "
                  f"{mean:>12} {str(last)[:14]:>14}  {ss.unit}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_id(s: str) -> int:
    return int(s, 0) if s.lower().startswith("0x") else int(s, 16)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Prosta analiza logow CAN w formacie Vector BLF.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Przyklady:")[1] if "Przyklady:" in __doc__ else None,
    )
    ap.add_argument("files", nargs="+", help="plik(i) .blf (dozwolone wzorce, np. logs/*.blf)")
    ap.add_argument("--dbc", nargs="+", default=[], help="plik(i) DBC do dekodowania sygnalow")
    ap.add_argument("--signals", action="store_true", help="wypisz statystyki sygnalow (wymaga --dbc)")
    ap.add_argument("--channel", nargs="+", type=int, help="analizuj tylko te kanaly")
    ap.add_argument("--id", nargs="+", type=parse_id, help="analizuj tylko te ID (hex, np. 0x100 1A0)")
    ap.add_argument("--bitrate", type=int, default=500_000, help="predkosc magistrali [bit/s] (domyslnie 500000)")
    ap.add_argument("--sort", choices=["count", "id", "period"], default="count", help="sortowanie tabeli ID")
    ap.add_argument("--top", type=int, default=0, help="pokaz tylko N pierwszych ID")
    ap.add_argument("--csv", metavar="PLIK", help="eksport surowych ramek do CSV")
    ap.add_argument("--csv-signals", metavar="PLIK", help="eksport zdekodowanych sygnalow do CSV (wymaga --dbc)")
    args = ap.parse_args()

    if (args.signals or args.csv_signals) and not args.dbc:
        ap.error("--signals / --csv-signals wymagaja --dbc")

    files: list[Path] = []
    for pattern in args.files:
        matched = glob.glob(pattern)
        files.extend(Path(p) for p in (matched or [pattern]))
    missing = [f for f in files if not f.is_file()]
    if missing:
        sys.exit("Nie znaleziono: " + ", ".join(map(str, missing)))

    db = load_dbc(args.dbc)

    raw_f = open(args.csv, "w", newline="", encoding="utf-8") if args.csv else None
    sig_f = open(args.csv_signals, "w", newline="", encoding="utf-8") if args.csv_signals else None
    try:
        raw_w = csv.writer(raw_f) if raw_f else None
        sig_w = csv.writer(sig_f) if sig_f else None
        if raw_w:
            raw_w.writerow(["file", "time_s", "channel", "id", "dlc", "type", "data"])
        if sig_w:
            sig_w.writerow(["file", "time_s", "channel", "message", "signal", "value", "unit"])
        for f in files:
            analyze(f, args, db, raw_w, sig_w)
    finally:
        for fh in (raw_f, sig_f):
            if fh:
                fh.close()

    if args.csv:
        print(f"\nZapisano ramki: {args.csv}")
    if args.csv_signals:
        print(f"Zapisano sygnaly: {args.csv_signals}")


if __name__ == "__main__":
    main()
