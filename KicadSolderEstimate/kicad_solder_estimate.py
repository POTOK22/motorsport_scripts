#!/usr/bin/env python3
"""
kicad_solder_estimate.py — szacunek zużycia cyny przy lutowaniu ręcznym (projekt KiCad).

Czyta plik .kicad_pcb (KiCad 5–9) bez zewnętrznych bibliotek i liczy dwa przypadki:

  SMD — każdy pad smd z warstwą pasty to jedno połączenie o stałej masie (SMD_MASS).

  THT — każdy pad przewlekany z elementem:
      V = (pole otworu − pole nogi) × grubość PCB × wypełnienie
        + menisk po stronie lutowania × (1 + ułamek menisku po stronie elementów)
      menisk ≈ bryła obrotowa o przekroju k·b·h (b — od nogi do krawędzi padu).

Zużycie drutu = stop / (1 − udział topnika w drucie). Szacunek ±30%.

Przykłady:
  python skrypt.py hardware
  python skrypt.py plytka.kicad_pcb --boards 5 --waste 0.3
  python skrypt.py plytka.kicad_pcb --exclude '^TP' --csv pady.csv
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


# ═══════════════════════════════ KALIBRACJA ═══════════════════════════════
# Domyślne wartości parametrów — zmieniaj tutaj. Każdą można też nadpisać
# z linii poleceń (nazwa opcji w komentarzu), bez edycji pliku.

# stop / drut
ALLOY = "Sn60Pb40"         # --alloy           stop lutowniczy (klucz z ALLOYS)
WIRE_FLUX = 0.025          # --wire-flux       zawartość topnika w drucie (ułamek wagowy)
WIRE_DIA = 0.7             # --wire-dia        średnica drutu [mm]

# SMD
SMD_MASS = 1.1             # --smd-mass        masa stopu na jedno połączenie SMD [mg]

# THT
PCB_THICKNESS = None       # --thickness       grubość PCB [mm]; None = odczyt z pliku .kicad_pcb
LEAD_CLEARANCE = 0.3       # --lead-clearance  średnica otworu − średnica nogi [mm]
BARREL_FILL = 1.0          # --barrel-fill     wypełnienie otworu cyną (IPC-A-610 kl. 2: min. 0.75)
FILLET_K = 0.35            # --fillet-k        kształt menisku: 0.21 wklęsły … 0.5 stożek
FILLET_MAX_H = 1.0         # --fillet-max-h    maks. wysokość menisku na nodze [mm]
TOP_FILLET = 0.5           # --top-fillet      menisk od strony elementów jako ułamek menisku od strony lutowania
MAX_THT_DRILL = 3.0        # --max-tht-drill   otwory od tej średnicy [mm] = otwory na śruby, pomijane

# zakres i wynik
BOARDS = 1                 # --boards          liczba płytek
WASTE = 0.2                # --waste           naddatek na straty (0.3 = +30%)
TOP_N = 10                 # --top             ile pozycji w rankingu footprintów


# ═══════════════════════════════ STAŁE ═══════════════════════════════

# Gęstości stopów [g/cm³ = mg/mm³]
# Sn60Pb40: 8.49–8.50 g/cm³ wg kart katalogowych (AIM, Alpha) — przyjęte 8.50
ALLOYS = {
    "Sn60Pb40": 8.50,
    "Sn63Pb37": 8.40,
    "SAC305": 7.38,
}

DEFAULT_PCB_THICKNESS = 1.6                   # [mm], gdy plik jej nie podaje
PASTE_LAYERS = {"F.Paste", "B.Paste", "*.Paste"}
NO_PART_ATTRS = {"exclude_from_bom", "board_only"}

# Powody pominięcia padów (klucze licznika i treść w raporcie)
SKIP_DNP = "elementy DNP"
SKIP_EXCLUDED = "elementy z --exclude"
SKIP_BARE_SMD = "pady SMD bez pasty (testpointy, pady pod przewód)"
SKIP_THERMAL_VIA = "przelotki termiczne w footprintach"
SKIP_NO_PART = "pady THT bez elementu (otwory montażowe)"
SKIP_SCREW_HOLE = "otwory na śruby"


# ═══════════════════════════════ ODCZYT PLIKU KICAD ═══════════════════════════════

_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\(|\)|[^\s()"]+')


def parse_sexpr(text: str) -> list:
    """Tekst S-expression → zagnieżdżone listy, np. (pad "1" smd) → ["pad", "1", "smd"]."""
    stack: list[list] = [[]]
    for token in _TOKEN_RE.findall(text):
        if token == "(":
            stack.append([])
        elif token == ")":
            node = stack.pop()
            stack[-1].append(node)
        elif token.startswith('"'):
            stack[-1].append(token[1:-1].replace('\\"', '"').replace("\\\\", "\\"))
        else:
            stack[-1].append(token)
    return stack[0][0]


def child(node, name):
    """Pierwszy węzeł-dziecko o nazwie `name` albo None."""
    for c in (node or [])[1:]:
        if isinstance(c, list) and c and c[0] == name:
            return c
    return None


def children(node, name) -> list:
    """Wszystkie węzły-dzieci o nazwie `name`."""
    return [c for c in node[1:] if isinstance(c, list) and c and c[0] == name]


def number(node, name, default: float = 0.0) -> float:
    """Wartość liczbowa (name X) z węzła albo `default`."""
    try:
        return float(child(node, name)[1])
    except (TypeError, IndexError, ValueError):
        return default


# ═══════════════════════════════ GEOMETRIA ═══════════════════════════════

def oval_area(a: float, b: float) -> float:
    """Pole owalu (stadionu) a×b [mm²]; dla a == b to koło."""
    short, long = min(a, b), max(a, b)
    return (long - short) * short + math.pi * short ** 2 / 4


def pad_size(pad) -> tuple[float, float]:
    """Rozmiar padu (w, h) [mm]."""
    size = child(pad, "size")
    w = float(size[1])
    h = float(size[2]) if len(size) > 2 else w
    return w, h


def pad_area(pad) -> float:
    """Pole miedzi padu [mm²]. Kształty custom przybliżamy prostokątem kotwicy."""
    shape = pad[3]
    w, h = pad_size(pad)
    if shape == "circle":
        return math.pi * w ** 2 / 4
    if shape == "oval":
        return oval_area(w, h)
    if shape == "roundrect":
        r = min(number(pad, "roundrect_rratio", 0.25), 0.5) * min(w, h)
        return w * h - (4 - math.pi) * r ** 2
    return w * h  # rect, trapezoid, chamfered_rect, custom


def drill_size(pad) -> tuple[float, float] | None:
    """Wymiary otworu (dx, dy) [mm] albo None. Obsługuje (drill d) i (drill oval dx dy)."""
    drill = child(pad, "drill")
    if drill is None:
        return None
    values = []
    for token in drill[1:]:
        try:
            values.append(float(token))
        except (TypeError, ValueError):
            pass  # "oval", (offset …)
    if not values or values[0] <= 0:
        return None
    dx = values[0]
    dy = values[1] if len(values) > 1 else dx
    return dx, dy


# ═══════════════════════════════ MODEL LUTU THT ═══════════════════════════════

def tht_volume(pad_copper: float, hole: tuple[float, float], pcb_thickness: float, cfg) -> float:
    """Objętość stopu [mm³] w jednym połączeniu THT: wypełnienie otworu + meniski."""
    hx, hy = hole

    # 1) cyna w otworze, wokół nogi
    lead_area = oval_area(max(hx - cfg.lead_clearance, hx / 2),
                          max(hy - cfg.lead_clearance, hy / 2))
    barrel = (oval_area(hx, hy) - lead_area) * pcb_thickness * cfg.barrel_fill

    # 2) menisk: przekrój k·b·h obracany wokół nogi (tw. Pappusa)
    r_lead = math.sqrt(lead_area / math.pi)
    r_pad = math.sqrt(pad_copper / math.pi)       # promień zastępczy padu
    b = r_pad - r_lead                            # od nogi do krawędzi padu
    if b <= 0:
        return barrel
    h = min(b, cfg.fillet_max_h)                  # wysokość zwilżenia nogi
    r_centroid = r_lead + b / 3                   # środek ciężkości przekroju
    fillet = 2 * math.pi * r_centroid * cfg.fillet_k * b * h

    return barrel + fillet * (1 + cfg.top_fillet)


# ═══════════════════════════════ ANALIZA PŁYTKI ═══════════════════════════════

@dataclass
class Joint:
    """Jedno połączenie lutowane."""
    ref: str           # oznaczenie elementu, np. R12
    footprint: str     # pełna nazwa footprintu, np. Resistor_SMD:R_0603_1608Metric
    pad: str           # numer padu
    process: str       # "SMD" albo "THT"
    volume_mm3: float
    mass_mg: float


@dataclass
class Board:
    """Wynik analizy płytki."""
    joints: list[Joint]
    skipped: dict[str, int]
    thickness: float   # [mm]
    density: float     # [g/cm³]


def footprints(board):
    """Węzły footprintów (KiCad 6+: footprint, KiCad 5: module)."""
    return [n for n in board[1:] if isinstance(n, list) and n and n[0] in ("footprint", "module")]


def fp_reference(fp) -> str:
    for c in fp[1:]:
        if isinstance(c, list) and len(c) > 2 and (
                c[:2] == ["fp_text", "reference"]          # KiCad 5–7
                or c[:2] == ["property", "Reference"]):    # KiCad 8+
            return c[2]
    return "?"


def fp_attrs(fp) -> set:
    attr = child(fp, "attr")
    return set(attr[1:]) if attr else set()


def is_dnp(fp) -> bool:
    dnp = child(fp, "dnp")
    return "dnp" in fp_attrs(fp) or (dnp is not None and (len(dnp) == 1 or dnp[1] in ("yes", "true")))


def has_part(fp) -> bool:
    """Czy na footprincie siedzi element (a nie np. otwór montażowy czy logo)."""
    return not (fp_attrs(fp) & NO_PART_ATTRS) and "MountingHole" not in str(fp[1])


def pad_layers(pad) -> set:
    layers = child(pad, "layers")
    return set(layers[1:]) if layers else set()


def analyze(board_node, cfg) -> Board:
    density = cfg.alloy_density or ALLOYS[cfg.alloy]
    thickness = cfg.thickness or number(child(board_node, "general"), "thickness", DEFAULT_PCB_THICKNESS)
    exclude = [re.compile(rx) for rx in cfg.exclude]

    joints: list[Joint] = []
    skipped: dict[str, int] = defaultdict(int)

    for fp in footprints(board_node):
        ref = fp_reference(fp)
        if is_dnp(fp) and not cfg.include_dnp:
            skipped[SKIP_DNP] += 1
            continue
        if any(rx.search(ref) for rx in exclude):
            skipped[SKIP_EXCLUDED] += 1
            continue

        footprint = str(fp[1])
        with_part = has_part(fp)

        for pad in children(fp, "pad"):
            if len(pad) < 4:
                continue
            pad_name, pad_type = str(pad[1]), pad[2]
            layers = pad_layers(pad)
            exposed = any(layer.endswith(".Mask") for layer in layers)

            if pad_type == "smd":
                if not (exposed and layers & PASTE_LAYERS and with_part):
                    skipped[SKIP_BARE_SMD] += 1
                    continue
                volume = cfg.smd_mass / density
                joints.append(Joint(ref, footprint, pad_name, "SMD", volume, cfg.smd_mass))

            elif pad_type == "thru_hole":
                hole = drill_size(pad)
                if not exposed:
                    skipped[SKIP_THERMAL_VIA] += 1
                elif not with_part:
                    skipped[SKIP_NO_PART] += 1
                elif hole and min(hole) >= cfg.max_tht_drill:
                    skipped[SKIP_SCREW_HOLE] += 1
                elif hole:
                    volume = tht_volume(pad_area(pad), hole, thickness, cfg)
                    joints.append(Joint(ref, footprint, pad_name, "THT", volume, volume * density))

    return Board(joints, dict(skipped), thickness, density)


# ═══════════════════════════════ RAPORT ═══════════════════════════════

COLUMNS = ("SMD", "THT", "RAZEM")


def fmt_mass(mg: float) -> str:
    return f"{mg:.1f} mg" if mg < 1000 else f"{mg / 1000:.2f} g"


def table_row(label: str, values) -> str:
    return f"  {label:<28}" + "".join(f"{v:>13}" for v in values)


def report_header(board: Board, cfg, pcb: Path) -> list[str]:
    alloy = "własny stop" if cfg.alloy_density else cfg.alloy
    return [
        f"Płytka:  {pcb.name}  (grubość {board.thickness:.2f} mm)",
        f"Stop:    {alloy}, gęstość {board.density:.2f} g/cm³",
        f"Drut:    Ø{cfg.wire_dia:g} mm, {cfg.wire_flux * 100:.1f}% topnika",
        f"SMD:     {cfg.smd_mass:g} mg stopu na połączenie",
    ]


def report_summary(board: Board, cfg) -> list[str]:
    groups = {
        "SMD": [j for j in board.joints if j.process == "SMD"],
        "THT": [j for j in board.joints if j.process == "THT"],
        "RAZEM": board.joints,
    }
    count = [len(groups[c]) for c in COLUMNS]
    volume = [sum(j.volume_mm3 for j in groups[c]) for c in COLUMNS]   # mm³
    mass = [sum(j.mass_mg for j in groups[c]) for c in COLUMNS]        # mg
    wire_section = math.pi * cfg.wire_dia ** 2 / 4                     # mm²

    # wiersze zależne od liczby płytek k
    def volume_row(k: float) -> str:
        return table_row("objętość stopu [cm³]", [f"{v * k / 1000:.4f}" for v in volume])

    def wire_mass_row(k: float) -> str:
        return table_row("drut z topnikiem", [fmt_mass(m * k / (1 - cfg.wire_flux)) for m in mass])

    def wire_length_row(k: float) -> str:
        return table_row("długość drutu", [f"{v * k / wire_section / 10:.1f} cm" for v in volume])

    lines = [
        f"{'Na 1 płytkę':<30}" + "".join(f"{c:>13}" for c in COLUMNS),
        table_row("połączenia [szt.]", count),
        volume_row(1),
        table_row("masa stopu", [fmt_mass(m) for m in mass]),
        table_row("średnio na połączenie", [fmt_mass(m / n) if n else "—" for m, n in zip(mass, count)]),
        wire_mass_row(1),
        wire_length_row(1),
    ]

    batch = cfg.boards * (1 + cfg.waste)
    if batch != 1:
        extra = f" + {cfg.waste * 100:.0f}% naddatku" if cfg.waste else ""
        lines += [
            "",
            f"Na {cfg.boards} szt.{extra}:",
            volume_row(batch),
            wire_mass_row(batch),
            wire_length_row(batch),
        ]
    return lines


def report_ranking(board: Board, cfg) -> list[str]:
    """Footprinty, na które idzie najwięcej cyny."""
    by_fp = defaultdict(lambda: {"refs": set(), "pads": 0, "mg": 0.0, "process": set()})
    for j in board.joints:
        entry = by_fp[j.footprint.split(":")[-1]]   # bez nazwy biblioteki
        entry["refs"].add(j.ref)
        entry["pads"] += 1
        entry["mg"] += j.mass_mg
        entry["process"].add(j.process)

    top = sorted(by_fp.items(), key=lambda kv: kv[1]["mg"], reverse=True)[:cfg.top]
    if not top:
        return []

    total = sum(j.mass_mg for j in board.joints)
    lines = [
        f"Największe zużycie wg typu elementu (top {len(top)}):",
        f"  {'footprint':<44}{'szt.':>5}{'pady':>6}  {'proces':<9}{'stop':>10}{'udział':>8}",
    ]
    for name, e in top:
        process = "+".join(sorted(e["process"]))
        share = e["mg"] / total * 100
        lines.append(f"  {name[:43]:<44}{len(e['refs']):>5}{e['pads']:>6}  "
                     f"{process:<9}{fmt_mass(e['mg']):>10}{share:7.1f}%")
    return lines


def report_skipped(board: Board, cfg) -> list[str]:
    if not board.skipped:
        return []
    notes = []
    for reason, n in board.skipped.items():
        if reason == SKIP_SCREW_HOLE:
            reason = f"otwory ≥ {cfg.max_tht_drill} mm (na śruby)"
        notes.append(f"{n} — {reason}")
    return ["Pominięte: " + "; ".join(notes)]


def report(board: Board, cfg, pcb: Path) -> str:
    sections = [
        report_header(board, cfg, pcb),
        report_summary(board, cfg),
        report_ranking(board, cfg),
        report_skipped(board, cfg),
    ]
    return "\n\n".join("\n".join(s) for s in sections if s)


def write_csv(joints: list[Joint], path: str) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["ref", "footprint", "pad", "process", "volume_mm3", "mass_mg"])
        for j in joints:
            writer.writerow([j.ref, j.footprint, j.pad, j.process,
                             round(j.volume_mm3, 4), round(j.mass_mg, 3)])


# ═══════════════════════════════ CLI ═══════════════════════════════

def find_pcb(arg: str) -> Path:
    """Plik .kicad_pcb z podanej ścieżki: pliku .kicad_pcb / .kicad_pro albo katalogu projektu."""
    path = Path(arg)
    if path.is_dir():
        pcbs = sorted(path.glob("*.kicad_pcb"))
        if not pcbs:
            sys.exit(f"Brak pliku .kicad_pcb w katalogu {path}")
        return pcbs[0]
    path = path.with_suffix(".kicad_pcb")
    if not path.exists():
        sys.exit(f"Nie znaleziono pliku: {path}")
    return path


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Szacuje zużycie cyny przy ręcznym lutowaniu SMD i THT na podstawie pliku .kicad_pcb.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("pcb", help="plik .kicad_pcb, .kicad_pro albo katalog projektu")

    g = ap.add_argument_group("stop / drut")
    g.add_argument("--alloy", choices=ALLOYS, default=ALLOY, help="stop lutowniczy")
    g.add_argument("--alloy-density", type=float, help="własna gęstość stopu [g/cm³] (nadpisuje --alloy)")
    g.add_argument("--wire-flux", type=float, default=WIRE_FLUX, help="zawartość topnika w drucie (wagowo)")
    g.add_argument("--wire-dia", type=float, default=WIRE_DIA, help="średnica drutu [mm]")

    g = ap.add_argument_group("SMD")
    g.add_argument("--smd-mass", type=float, default=SMD_MASS, help="masa stopu na jedno połączenie SMD [mg]")

    g = ap.add_argument_group("THT")
    g.add_argument("--thickness", type=float, default=PCB_THICKNESS, help="grubość PCB [mm] (None = z pliku)")
    g.add_argument("--lead-clearance", type=float, default=LEAD_CLEARANCE,
                   help="otwór − średnica nogi [mm] (średnicy nogi nie ma w PCB)")
    g.add_argument("--barrel-fill", type=float, default=BARREL_FILL,
                   help="wypełnienie otworu (IPC-A-610 kl. 2: min. 0.75)")
    g.add_argument("--fillet-k", type=float, default=FILLET_K,
                   help="kształt menisku: 0.21 wklęsły … 0.5 stożek")
    g.add_argument("--fillet-max-h", type=float, default=FILLET_MAX_H,
                   help="maks. wysokość menisku na nodze [mm]")
    g.add_argument("--top-fillet", type=float, default=TOP_FILLET,
                   help="menisk po stronie elementów jako ułamek menisku po stronie lutowania")
    g.add_argument("--max-tht-drill", type=float, default=MAX_THT_DRILL,
                   help="otwory od tej średnicy [mm] traktujemy jako otwory na śruby")

    g = ap.add_argument_group("zakres i wynik")
    g.add_argument("--boards", type=int, default=BOARDS, help="liczba płytek")
    g.add_argument("--waste", type=float, default=WASTE,
                   help="naddatek na straty, np. 0.3 = +30%% (końcówki drutu, cyna na grocie)")
    g.add_argument("--include-dnp", action="store_true", help="licz też elementy oznaczone DNP")
    g.add_argument("--exclude", nargs="*", default=[], metavar="REGEX",
                   help="pomiń elementy, których oznaczenie pasuje do wyrażenia, np. '^TP' '^J'")
    g.add_argument("--top", type=int, default=TOP_N, help="ile pozycji pokazać w rankingu")
    g.add_argument("--csv", help="zapisz listę połączeń do pliku CSV")
    return ap


def validate(cfg) -> None:
    errors = []
    if not 0 <= cfg.wire_flux < 1:
        errors.append("--wire-flux musi być w [0, 1)")
    if cfg.smd_mass <= 0:
        errors.append("--smd-mass musi być > 0")
    if cfg.wire_dia <= 0:
        errors.append("--wire-dia musi być > 0")
    if cfg.waste < 0:
        errors.append("--waste musi być ≥ 0")
    if cfg.boards < 1:
        errors.append("--boards musi być ≥ 1")
    if errors:
        sys.exit("Niepoprawne parametry: " + "; ".join(errors))


def main(argv=None) -> None:
    for stream in (sys.stdout, sys.stderr):  # konsola Windows bywa w cp1250
        stream.reconfigure(encoding="utf-8", errors="replace")
    cfg = build_parser().parse_args(argv)
    validate(cfg)

    pcb = find_pcb(cfg.pcb)
    text = pcb.read_text(encoding="utf-8", errors="replace")
    if not text.lstrip().startswith("(kicad_pcb"):
        sys.exit(f"{pcb} nie wygląda na plik .kicad_pcb (KiCad 5+).")

    board = analyze(parse_sexpr(text), cfg)
    if not board.joints:
        sys.exit("Nie znaleziono połączeń do lutowania.")

    print(report(board, cfg, pcb))
    if cfg.csv:
        write_csv(board.joints, cfg.csv)
        print(f"\nLista połączeń zapisana do {cfg.csv}")


if __name__ == "__main__":
    main()
