# Motorsport Scripts

Zbior prostych skryptow Pythona przydatnych przy pracy nad elektronika bolidu.

| Folder | Opis |
|--------|------|
| `KicadFootprintRanking/` | Ranking najczesciej uzywanych footprintow w projektach KiCad (kandydaci do wspolnej biblioteki). |
| `KicadSolderEstimate/` | Szacunek zuzycia cyny przy lutowaniu recznym plytki KiCad (SMD + THT). |
| `CanBlfAnalyzer/` | Analiza logow CAN w formacie Vector BLF (statystyki ID, okresy, obciazenie magistrali, dekodowanie DBC, eksport CSV). |

## Uzycie

Kazdy folder ma wlasny `requirements.txt`:

```bash
cd CanBlfAnalyzer
python -m venv env
env\Scripts\activate          # Windows (Linux/macOS: source env/bin/activate)
pip install -r requirements.txt
python can_blf_analyzer.py --help
```

Skrypty KiCad nie maja zewnetrznych zaleznosci - wystarczy Python 3.8+.
Opcje kazdego skryptu: `python <skrypt>.py --help`.
