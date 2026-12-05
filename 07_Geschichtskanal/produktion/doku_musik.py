"""Musik für die Dokumaschine: eigens komponierte Stücke über ElevenLabs Music, Abschnitte mit fester Dauer.

Aufruf (nur im Workflow doku-musik):  python doku_musik.py [--nur A,B] [--probe]
Eingabe: Umgebungsvariable DOKU_MUSIK (JSON):
  {"id": "L003", "grenze_sekunden": 720, "modell": "music_v2_5",
   "stuecke": [{"name": "A", "plan": {"chunks": [{"text": "[Intro]", "duration_ms": 30000,
                 "positive_styles": [...], "negative_styles": [...], "context_adherence": "high"}]}}]}
Ergebnis in $GK_ARBEIT/doku_musik/: musik_<name>.mp3 (192 kbit/s), musik_<name>.wav (44,1 kHz, mono), bericht.json.
Kosten: Credits aus dem ElevenLabs-Abo. Das Skript bricht ab, wenn die bestellte Dauer die Grenze im Auftrag
überschreitet, und erzeugt nach dem ersten Fehler nichts weiter. Mit --probe entsteht nur ein Sinuston (Technikprobe).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from anbieter import AnbieterFehler, _http, _schluessel

ARBEIT = Path(os.environ.get("GK_ARBEIT", "arbeit")) / "doku_musik"
HARTE_GRENZE_S = 900


def dauer(p: Path) -> float:
    aus = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                         check=True, capture_output=True, text=True).stdout.strip()
    return float(aus)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--nur", default="")
    ap.add_argument("--probe", action="store_true")
    a = ap.parse_args()
    spec = json.loads(os.environ.get("DOKU_MUSIK", "").strip() or "{}")
    if not re.fullmatch(r"[A-Z][A-Z0-9-]{1,11}", str(spec.get("id", ""))):
        sys.exit("id ungültig")
    modell = str(spec.get("modell", "music_v2_5"))
    if not re.fullmatch(r"[a-z0-9_.]{3,40}", modell):
        sys.exit("modell ungültig")
    wahl = {x.strip() for x in a.nur.split(",") if x.strip()}
    stuecke = [s for s in spec.get("stuecke", []) if not wahl or s.get("name") in wahl]
    if not stuecke:
        sys.exit("keine Stücke im Auftrag")
    gesamt = 0.0
    for s in stuecke:
        if not re.fullmatch(r"[A-Za-z0-9]{1,12}", str(s.get("name", ""))):
            sys.exit("Stückname ungültig")
        chunks = s.get("plan", {}).get("chunks") or []
        if not chunks:
            sys.exit(f"Stück {s['name']}: kein Plan")
        for c in chunks:
            if not 3000 <= int(c.get("duration_ms", 0)) <= 120000:
                sys.exit(f"Stück {s['name']}: Abschnitte müssen 3 bis 120 Sekunden lang sein")
        gesamt += sum(int(c["duration_ms"]) for c in chunks) / 1000
    grenze = min(HARTE_GRENZE_S, float(spec.get("grenze_sekunden", 0)))
    if gesamt > grenze:
        sys.exit(f"{gesamt:.0f} s bestellt, Grenze {grenze:.0f} s")
    ARBEIT.mkdir(parents=True, exist_ok=True)
    zeilen, fehler = [], []
    for s in stuecke:
        soll = sum(int(c["duration_ms"]) for c in s["plan"]["chunks"]) / 1000
        mp3 = ARBEIT / f"musik_{s['name']}.mp3"
        try:
            if a.probe:
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=f=110:d={soll}", "-c:a", "libmp3lame", "-b:a", "128k", str(mp3)], check=True)
            else:
                _, _, roh = _http("POST", "https://api.elevenlabs.io/v1/music?output_format=mp3_44100_192",
                                  {"xi-api-key": _schluessel("ELEVENLABS_API_KEY"), "Content-Type": "application/json"},
                                  json.dumps({"composition_plan": s["plan"], "model_id": modell}).encode(), zeit=900)
                mp3.write_bytes(roh)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp3), "-ac", "1", "-ar", "44100", "-c:a", "pcm_s16le", str(mp3.with_suffix(".wav"))], check=True)
            ist = dauer(mp3)
            zeilen.append({"name": s["name"], "soll_s": round(soll, 1), "ist_s": round(ist, 1), "abschnitte": len(s["plan"]["chunks"])})
            print(f"Stück {s['name']}: {ist:.1f} s (bestellt {soll:.1f} s)", flush=True)
        except (AnbieterFehler, subprocess.CalledProcessError, ValueError) as e:
            fehler.append(f"Stück {s['name']}: {type(e).__name__}: {str(e)[:300]}")
            print("FEHLER", fehler[-1])
            break
    bericht = {"id": spec["id"], "modell": modell, "probe": a.probe, "bestellt_s": round(gesamt, 1), "stuecke": zeilen, "fehler": fehler}
    (ARBEIT / "bericht.json").write_text(json.dumps(bericht, ensure_ascii=False, indent=1), encoding="utf-8")
    zeile = f"doku-musik {spec['id']}: {len(zeilen)} Stücke, {sum(z['ist_s'] for z in zeilen):.0f} s (bestellt {gesamt:.0f} s)" + (f" · FEHLER: {fehler}" if fehler else "")
    print(zeile)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write(zeile + "\n")
    return 1 if fehler else 0


if __name__ == "__main__":
    sys.exit(main())
