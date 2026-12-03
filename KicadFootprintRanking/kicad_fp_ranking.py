#!/usr/bin/env python3
"""
kicad_fp_ranking.py - ranking najczesciej uzywanych footprintow w projektach KiCad.

Cel: znalezc "prawdziwe" komponenty (scalaki, zlacza, tranzystory, przyciski...)
ktore warto wrzucic do teamowej biblioteki KiCada. Domyslnie pomija rzeczy
oczywiste/generyczne: rezystory, kondensatory, cewki chipowe, ferryty,
bezpieczniki, testpointy, zworki lutowane, net-tie, otwory montazowe,
fiduciale, logotypy i grafiki.

Przeszukiwanie: rekurencyjnie WSZYSTKIE podfoldery (takze te, w ktorych juz
jest plytka - projekty czesto maja pod-plytki w podfolderach). Pomija tylko
foldery *-backups, .git itp. Na koncu raportuje:
  - foldery, ktorych nie dalo sie otworzyc,
  - projekty (.kicad_pro / .pro) bez pliku .kicad_pcb,
  - opcjonalnie liste wszystkich znalezionych plytek (--list-boards).

Przyklady:
    python kicad_fp_ranking.py /PCB
    python kicad_fp_ranking.py /PCB --top 50 --csv ranking.csv
    python kicad_fp_ranking.py /PCB --list-boards          # sprawdz, czy wszystkie plytki sa
    python kicad_fp_ranking.py /PCB --show-ignored         # sprawdz, co zostalo odfiltrowane
    python kicad_fp_ranking.py /PCB --merge-libs --sort instances
    python kicad_fp_ranking.py /PCB --keep-all             # bez zadnego filtrowania
"""
import argparse
import csv
import hashlib
import os
import re
import sys
from collections import Counter, defaultdict

# --- domyslne filtry -------------------------------------------------------

# Prefiksy desygnatorow pomijane domyslnie:
#   R/RN rezystory, C kondensatory, FB ferryty, F bezpieczniki, TP testpointy,
#   NT net-tie, H/MH otwory, FID fiduciale, G/LOGO/REF grafiki, # symbole wirtualne
DEFAULT_IGNORE_PREFIXES = [
    "R", "RN", "C", "FB", "F", "TP", "NT",
    "H", "MH", "FID", "G", "LOGO", "REF", "#",
]

# Wzorce nazw footprintow ("Lib:Nazwa") pomijane domyslnie, niezaleznie od desygnatora
DEFAULT_IGNORE_FP_PATTERNS = [
    # rezystory / kondensatory
    r"^(Resistor|Capacitor)_[^:]*:",
    r"(^|:)(R|C|CP)_(\d{4}|\d{2}\d{2}Metric|Array|Axial|Disc|Rect|Radial|Elec|Tantalum)",
    # cewki chipowe i ferryty (dlawiki mocy zostaja!)
    r"(^|:)L_\d{4}(_|$)",
    r"(?i)(^|:|_)(ferrite|bead)",
    # bezpieczniki
    r"^Fuse[^:]*:",
    r"(?i)(^|:)(fuse|ptc|polyfuse)",
    # testpointy
    r"^TestPoint[^:]*:",
    r"(?i)testpoint",
    # zworki lutowane, net-tie
    r"(?i)solderjumper",
    r"^NetTie[^:]*:",
    r"(?i)(^|:)nettie",
    # mechanika / grafika
    r"(?i)mountinghole",
    r"(?i)fiducial",
    r"(?i)logo",
    r"(?i)kibuzzard",
    r"^(Symbol|Graphic|MountingEquipment)[^:]*:",
]

SKIP_DIRS = {".git", ".svn", ".hg", "__pycache__", "node_modules", ".history"}

# --- parsowanie ------------------------------------------------------------

FP_START_RE = re.compile(
    r'^\s*\((?:footprint|module)\s+(?:"((?:[^"\\]|\\.)*)"|([^\s()]+))',
    re.MULTILINE,
)
REF_RE = re.compile(
    r'\((?:property\s+"Reference"|fp_text\s+reference)\s+'
    r'(?:"((?:[^"\\]|\\.)*)"|([^\s()]+))'
)
VAL_RE = re.compile(
    r'\((?:property\s+"Value"|fp_text\s+value)\s+'
    r'(?:"((?:[^"\\]|\\.)*)"|([^\s()]+))'
)
BOARD_ONLY_RE = re.compile(r"\(attr\b[^)]*\bboard_only\b")


def first_group(m):
    if not m:
        return ""
    return m.group(1) if m.group(1) is not None else m.group(2)


def ref_prefix(ref):
    m = re.match(r"[A-Za-z_#*]+", ref)
    return m.group(0).rstrip("*").upper() if m else ""


def parse_board(text):
    """Zwraca liste (footprint, reference, value, board_only) z pliku .kicad_pcb."""
    starts = list(FP_START_RE.finditer(text))
    out = []
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
        block = text[m.end():end]
        out.append((
            first_group(m),
            first_group(REF_RE.search(block)),
            first_group(VAL_RE.search(block)),
            bool(BOARD_ONLY_RE.search(block[:2000])),
        ))
    return out


def is_backup_dir(d):
    return d.lower().endswith("-backups")


def scan(root, follow_links=False):
    """Rekurencyjnie przechodzi CALE drzewo. Zwraca (plytki, bledy, projekty_bez_pcb)."""
    boards, errors, orphans = [], [], []

    def onerror(e):
        errors.append(f"{e.filename}: {e.strerror}")

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror, followlinks=follow_links):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not is_backup_dir(d))
        lower = [f.lower() for f in filenames]
        pcbs = [
            f for f, l in zip(filenames, lower)
            if l.endswith(".kicad_pcb") and not f.startswith(("_autosave", "~", "."))
        ]
        boards.extend(os.path.join(dirpath, f) for f in sorted(pcbs))
        if not pcbs and any(l.endswith((".kicad_pro", ".pro")) for l in lower):
            orphans.append(dirpath)
    return boards, errors, orphans


# --- main ------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Ranking footprintow z plikow .kicad_pcb")
    ap.add_argument("root", nargs="?", default=".", help="katalog startowy (domyslnie .)")
    ap.add_argument("--top", type=int, default=30, help="ile pozycji pokazac (0 = wszystkie)")
    ap.add_argument("--sort", choices=["boards", "instances"], default="boards",
                    help="boards = w ilu plytkach wystepuje (domyslnie), instances = laczna liczba sztuk")
    ap.add_argument("--merge-libs", action="store_true",
                    help="lacz ten sam footprint z roznych bibliotek (porownuje tylko nazwe)")
    ap.add_argument("--ignore-prefix", nargs="*", default=None,
                    help=f"ZASTEPUJE domyslne prefiksy (domyslnie: {' '.join(DEFAULT_IGNORE_PREFIXES)})")
    ap.add_argument("--also-ignore-prefix", nargs="*", default=[],
                    help="DODAJE prefiksy do domyslnych, np. --also-ignore-prefix L D LED")
    ap.add_argument("--ignore-fp", nargs="*", default=[],
                    help="dodatkowe regexy nazw footprintow do pominiecia")
    ap.add_argument("--keep-all", action="store_true", help="wylacz wszystkie filtry")
    ap.add_argument("--keep-board-only", action="store_true",
                    help="nie pomijaj footprintow z atrybutem board_only")
    ap.add_argument("--follow-links", action="store_true", help="wchodz tez w dowiazania symboliczne")
    ap.add_argument("--list-boards", action="store_true", help="wypisz wszystkie znalezione plytki")
    ap.add_argument("--show-ignored", action="store_true", help="wypisz ranking odfiltrowanych footprintow")
    ap.add_argument("--csv", metavar="PLIK", help="zapisz pelny ranking do CSV")
    args = ap.parse_args()

    if not os.path.isdir(args.root):
        print(f"Brak katalogu: {args.root}", file=sys.stderr)
        return 1

    base = DEFAULT_IGNORE_PREFIXES if args.ignore_prefix is None else args.ignore_prefix
    ignore_prefixes = {p.upper() for p in list(base) + args.also_ignore_prefix}
    ignore_fp = [re.compile(p) for p in DEFAULT_IGNORE_FP_PATTERNS + args.ignore_fp]
    if args.keep_all:
        ignore_prefixes, ignore_fp = set(), []

    board_paths, scan_errors, orphans = scan(args.root, args.follow_links)

    instances, ignored = Counter(), Counter()
    boards = defaultdict(set)
    values = defaultdict(Counter)
    prefixes = defaultdict(Counter)
    seen_hashes = {}
    counted, dupes = [], []

    for path in board_paths:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as e:
            scan_errors.append(f"{path}: {e.strerror}")
            continue
        h = hashlib.sha1(raw).hexdigest()
        if h in seen_hashes:            # identyczna kopia plytki - nie licz drugi raz
            dupes.append((path, seen_hashes[h]))
            continue
        seen_hashes[h] = path
        text = raw.decode("utf-8", errors="replace")
        parsed = parse_board(text)
        counted.append((path, len(parsed)))

        for fp, ref, val, board_only in parsed:
            if not fp:
                continue
            pref = ref_prefix(ref)
            key = fp.split(":", 1)[-1] if args.merge_libs else fp
            if not args.keep_all and (
                (board_only and not args.keep_board_only)
                or pref in ignore_prefixes
                or any(p.search(fp) for p in ignore_fp)
            ):
                ignored[key] += 1
                continue
            instances[key] += 1
            boards[key].add(path)
            if val:
                values[key][val] += 1
            if pref:
                prefixes[key][pref] += 1

    root_abs = os.path.abspath(args.root)
    rel = lambda p: os.path.relpath(p, root_abs)

    if not counted:
        print(f"Nie znaleziono plikow .kicad_pcb w {root_abs}")
        return 1

    # --- raport pokrycia ---
    print(f"Katalog: {root_abs}")
    print(f"Znalezione plytki: {len(board_paths)}  |  policzone: {len(counted)}  |  "
          f"duplikaty (identyczne pliki): {len(dupes)}")
    empty = [p for p, n in counted if n == 0]
    if empty:
        print(f"! Plytki bez zadnego footprintu ({len(empty)}): " + ", ".join(rel(p) for p in empty))
    if scan_errors:
        print(f"! Nie udalo sie otworzyc ({len(scan_errors)}):")
        for e in scan_errors:
            print(f"    {e}")
    if orphans:
        print(f"! Projekty bez pliku .kicad_pcb ({len(orphans)}):")
        for d in orphans:
            print(f"    {rel(d)}")
    if args.list_boards:
        print("\nPlytki:")
        for p, n in counted:
            print(f"    {rel(p)}  ({n} footprintow)")
        for p, orig in dupes:
            print(f"    {rel(p)}  (duplikat {rel(orig)} - pominiety)")

    print(f"\nUnikalnych footprintow: {len(instances)}  |  odfiltrowanych sztuk: {sum(ignored.values())}")
    if not args.keep_all:
        print(f"Pomijane prefiksy: {' '.join(sorted(ignore_prefixes)) or '-'}")
    print()

    # --- ranking ---
    if args.sort == "boards":
        ranking = sorted(instances, key=lambda k: (-len(boards[k]), -instances[k], k))
    else:
        ranking = sorted(instances, key=lambda k: (-instances[k], -len(boards[k]), k))

    def fmt_values(k, n=3):
        return ", ".join(f"{v}({c})" for v, c in values[k].most_common(n))

    def fmt_pref(k):
        return "/".join(p for p, _ in prefixes[k].most_common(3))

    shown = ranking if args.top == 0 else ranking[:args.top]
    w = min(max((len(k) for k in shown), default=10), 70)
    print(f"{'#':>3}  {'Footprint':<{w}}  {'Plytki':>6}  {'Sztuki':>6}  {'Ref':<6}  Wartosci")
    print("-" * (w + 50))
    for i, k in enumerate(shown, 1):
        name = k if len(k) <= w else k[: w - 1] + "…"
        print(f"{i:>3}  {name:<{w}}  {len(boards[k]):>6}  {instances[k]:>6}  "
              f"{fmt_pref(k):<6}  {fmt_values(k)}")

    if args.show_ignored and ignored:
        print("\nOdfiltrowane (footprint: sztuki):")
        for k, c in ignored.most_common():
            print(f"    {c:>5}  {k}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            wr = csv.writer(fh)
            wr.writerow(["rank", "footprint", "library", "boards", "instances",
                         "ref_prefixes", "top_values", "board_files"])
            for i, k in enumerate(ranking, 1):
                lib = k.split(":", 1)[0] if ":" in k else ""
                wr.writerow([i, k, lib, len(boards[k]), instances[k], fmt_pref(k),
                             fmt_values(k, 10), "; ".join(sorted(rel(p) for p in boards[k]))])
        print(f"\nZapisano pelny ranking do {args.csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())