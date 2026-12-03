# Motorsport Scripts

Zbior prostych skryptow Pythona przydatnych przy pracy nad elektronika bolidu.

| Folder | Opis |
|--------|------|
| `KicadFootprintRanking/` | Ranking najczesciej uzywanych footprintow w projektach KiCad (kandydaci do wspolnej biblioteki). |
| `KicadSolderEstimate/` | Szacunek zuzycia cyny przy lutowaniu recznym plytki KiCad (SMD + THT). |

## Uzycie

Skrypty nie maja zewnetrznych zaleznosci - wystarczy Python 3.8+.
Kazdy folder ma `requirements.txt` (bez pakietow, tylko dla porzadku).

```bash
python KicadFootprintRanking/kicad_fp_ranking.py --help
python KicadSolderEstimate/kicad_solder_estimate.py --help
```
