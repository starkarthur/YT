"""Erzählstimme für die Dokumaschine: kapitelweise über ElevenLabs (Text to Dialogue mit Zeitmarken), je Einstellung geschnitten.

Aufruf (nur im Workflow doku-stimme):  python doku_stimme.py [--kapitel 0,1] [--probe]
Eingabe: Umgebungsvariable DOKU_SPEC (JSON):
  {"id": "L003", "voice_id": "...", "modell": "eleven_v4", "grenze_zeichen": 10000, "stabilitaet": 0.5,
   "kapitel": [{"nr": 0, "teile": [{"id": "s01a", "text": "..."}]}]}
Jede Einstellung ist eine eigene Eingabezeile derselben Stimme; die Antwort nennt je Zeile Anfang und Ende
(voice_segments) und Zeiten je Zeichen (alignment). Geschnitten wird in der Mitte der Pause zwischen zwei Zeilen.

Ergebnis in $GK_ARBEIT/doku_stimme/:
  vo_<id>.wav      Sprechaufnahme je Einstellung (44,1 kHz, mono) – so nimmt sie die Dokumaschine (Anbieter "dateien")
  auftrag.json     Text je Einstellung (die Maschine prüft damit, dass Aufnahme und Text zusammengehören)
  zeiten.json      je Einstellung: Zeichen und ihre Startzeiten ab Beginn der Aufnahme (für Einblendungen und Untertitel)
  kap_<n>.mp3      ganze Kapitel-Aufnahme, bericht.json (Sekunden, Zeichen, verbrauchte Zeichen laut Konto)
Kosten: Zeichen aus dem ElevenLabs-Abo. Das Skript liest den Kontostand vor und nach dem Lauf und bricht ab, wenn
der Text die Grenze im Auftrag überschreitet oder das Guthaben nicht reicht. Mit --probe entsteht nur Stille (Technikprobe).
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import wave
from pathlib import Path

from anbieter import AnbieterFehler, _schluessel, http_json

ARBEIT = Path(os.environ.get("GK_ARBEIT", "arbeit")) / "doku_stimme"
API = "https://api.elevenlabs.io"
HARTE_GRENZE = 12000   # mehr Zeichen nimmt dieses Skript in einem Lauf nie an
RATE = 44100


def lies_spec() -> dict:
    roh = os.environ.get("DOKU_SPEC", "").strip()
    if not roh:
        sys.exit("DOKU_SPEC fehlt")
    spec = json.loads(roh)
    if not re.fullmatch(r"[A-Z][A-Z0-9-]{1,11}", str(spec.get("id", ""))):
        sys.exit("id ungültig")
    if not re.fullmatch(r"[A-Za-z0-9]{10,40}", str(spec.get("voice_id", ""))):
        sys.exit("voice_id ungültig")
    if not re.fullmatch(r"[a-z0-9_.]{3,40}", str(spec.get("modell", ""))):
        sys.exit("modell ungültig")
    ids = set()
    for k in spec.get("kapitel", []):
        if not isinstance(k.get("nr"), int) or not k.get("teile"):
            sys.exit("Kapitel ohne nr oder ohne teile")
        for t in k["teile"]:
            if not re.fullmatch(r"[a-z0-9]{2,12}", str(t.get("id", ""))) or t["id"] in ids:
                sys.exit(f"Einstellungs-Kennung ungültig oder doppelt: {t.get('id')!r}")
            if not str(t.get("text", "")).strip():
                sys.exit(f"{t['id']}: leerer Text")
            ids.add(t["id"])
    if not ids:
        sys.exit("keine Einstellungen")
    return spec


def konto() -> tuple[int, int] | None:
    """Verbrauchte Zeichen und Grenze des Abos. None, wenn der Schlüssel den Kontostand nicht lesen darf (HTTP 401/403):
    Dann gilt allein die Zeichengrenze im Auftrag, und der Verbrauch ist auf der ElevenLabs-Seite nachzusehen."""
    try:
        r = http_json("GET", f"{API}/v1/user/subscription", {"xi-api-key": _schluessel("ELEVENLABS_API_KEY")})
    except AnbieterFehler as e:
        print("Kontostand nicht lesbar:", str(e)[:160])
        return None
    return int(r.get("character_count", 0)), int(r.get("character_limit", 0))


def schreibe_wav(pfad: Path, daten: bytes) -> None:
    with wave.open(str(pfad), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(daten)


def kapitel_sprechen(spec: dict, k: dict, davor: str, danach: str, probe: bool) -> dict:
    teile = k["teile"]
    if probe:
        # Technikprobe: Stille in passender Länge (rund 15 Zeichen je Sekunde), Zeitmarken gleichmäßig verteilt.
        t, segmente, zeichen, starts = 0.0, [], [], []
        for i, teil in enumerate(teile):
            d = max(0.6, len(teil["text"]) / 15)
            segmente.append({"dialogue_input_index": i, "start_time_seconds": t, "end_time_seconds": t + d,
                             "character_start_index": len(zeichen), "character_end_index": len(zeichen) + len(teil["text"])})
            for n, z in enumerate(teil["text"]):
                zeichen.append(z)
                starts.append(t + d * n / len(teil["text"]))
            t += d + 0.4
        roh = b"\x00\x00" * int(RATE * t)
        return {"pcm": roh, "segmente": segmente, "zeichen": zeichen, "starts": starts, "mp3": None}
    body = {"inputs": [{"text": t["text"], "voice_id": spec["voice_id"]} for t in teile], "model_id": spec["modell"],
            "settings": {"stability": float(spec.get("stabilitaet", 0.5))}, "seed": int(spec.get("seed", 3))}
    if davor:
        body["previous_text"] = davor[-100:]
    if danach:
        body["future_text"] = danach[:100]
    r = http_json("POST", f"{API}/v1/text-to-dialogue/with-timestamps?output_format=mp3_44100_128",
                  {"xi-api-key": _schluessel("ELEVENLABS_API_KEY")}, body, zeit=600)
    mp3 = base64.b64decode(r["audio_base64"])
    al = r.get("alignment") or {}
    segmente = r.get("voice_segments") or []
    if not segmente:
        raise AnbieterFehler("Antwort ohne voice_segments – Schnitt je Einstellung nicht möglich")
    pfad = ARBEIT / f"kap_{k['nr']}.mp3"
    pfad.write_bytes(mp3)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(pfad), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
                         check=True, capture_output=True).stdout
    return {"pcm": pcm, "segmente": segmente, "zeichen": al.get("characters") or [], "starts": al.get("character_start_times_seconds") or [], "mp3": pfad.name}


def schneiden(k: dict, erg: dict, auftrag: list, zeiten: dict) -> list[dict]:
    teile = k["teile"]
    dauer = len(erg["pcm"]) / 2 / RATE
    grenzen = []
    for i in range(len(teile)):
        seg = [s for s in erg["segmente"] if s.get("dialogue_input_index") == i]
        if not seg:
            raise AnbieterFehler(f"Kapitel {k['nr']}: keine Zeitmarke für Zeile {i} ({teile[i]['id']})")
        grenzen.append((min(s["start_time_seconds"] for s in seg), max(s["end_time_seconds"] for s in seg),
                        min(s["character_start_index"] for s in seg), max(s["character_end_index"] for s in seg)))
    for a, b in zip(grenzen, grenzen[1:]):
        if b[0] < a[0]:
            raise AnbieterFehler(f"Kapitel {k['nr']}: Zeitmarken nicht in der Reihenfolge der Zeilen")
    schnitte = [max(0.0, grenzen[0][0] - 0.06)]
    schnitte += [(a[1] + b[0]) / 2 if b[0] >= a[1] else b[0] for a, b in zip(grenzen, grenzen[1:])]
    schnitte.append(min(dauer, grenzen[-1][1] + 0.18))
    zeilen = []
    for teil, g, von, bis in zip(teile, grenzen, schnitte, schnitte[1:]):
        stueck = erg["pcm"][int(von * RATE) * 2:int(bis * RATE) * 2]
        schreibe_wav(ARBEIT / f"vo_{teil['id']}.wav", stueck)
        auftrag.append({"id": teil["id"], "kapitel": k["nr"], "text": teil["text"], "zeichen": len(teil["text"])})
        zeiten[teil["id"]] = {"zeichen": "".join(erg["zeichen"][g[2]:g[3]]), "start": [round(t - von, 3) for t in erg["starts"][g[2]:g[3]]],
                              "sprechbeginn": round(g[0] - von, 3), "sprechende": round(g[1] - von, 3)}
        zeilen.append({"id": teil["id"], "kapitel": k["nr"], "sekunden": round(bis - von, 3), "zeichen": len(teil["text"]),
                       "zeichen_je_sekunde": round(len(teil["text"]) / max(0.2, g[1] - g[0]), 1), "pause_danach": round(bis - g[1], 3)})
    return zeilen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kapitel", default="")
    ap.add_argument("--probe", action="store_true")
    a = ap.parse_args()
    spec = lies_spec()
    wahl = {int(x) for x in a.kapitel.split(",") if x.strip() != ""} if a.kapitel else None
    kapitel = [k for k in spec["kapitel"] if wahl is None or k["nr"] in wahl]
    if not kapitel:
        sys.exit("keines der gewünschten Kapitel steht im Auftrag")
    zeichen = sum(len(t["text"]) for k in kapitel for t in k["teile"])
    grenze = min(HARTE_GRENZE, int(spec.get("grenze_zeichen", 0)))
    if zeichen > grenze:
        sys.exit(f"{zeichen} Zeichen überschreiten die Grenze von {grenze}")
    for k in kapitel:
        n = sum(len(t["text"]) for t in k["teile"])
        if n > 2000:
            sys.exit(f"Kapitel {k['nr']}: {n} Zeichen, mehr als 2000 je Anfrage sind laut Dokumentation unzuverlässig – Kapitel teilen")
    ARBEIT.mkdir(parents=True, exist_ok=True)
    vorher = None
    if not a.probe:
        vorher = konto()
        if vorher:
            print(f"Konto vorher: {vorher[0]} von {vorher[1]} Zeichen verbraucht; dieser Lauf: {zeichen} Zeichen Text")
            if vorher[1] and vorher[1] - vorher[0] < zeichen:
                sys.exit("Guthaben im ElevenLabs-Abo reicht nicht für diesen Lauf")
    alle = sorted(spec["kapitel"], key=lambda k: k["nr"])
    auftrag, zeiten, zeilen, fehler = [], {}, [], []
    for k in kapitel:
        i = alle.index(k)
        davor = " ".join(t["text"] for t in alle[i - 1]["teile"]) if i > 0 else ""
        danach = " ".join(t["text"] for t in alle[i + 1]["teile"]) if i + 1 < len(alle) else ""
        try:
            erg = kapitel_sprechen(spec, k, davor, danach, a.probe)
            neu = schneiden(k, erg, auftrag, zeiten)
            zeilen += neu
            print(f"Kapitel {k['nr']}: {len(neu)} Einstellungen, {sum(z['sekunden'] for z in neu):.1f} s")
        except (AnbieterFehler, subprocess.CalledProcessError, KeyError) as e:
            fehler.append(f"Kapitel {k['nr']}: {type(e).__name__}: {e}")
            print("FEHLER", fehler[-1])
            break   # nach dem ersten Fehler nichts weiter erzeugen (keine Zeichen verbrauchen, die niemand nutzt)
    nachher = None if a.probe else konto()
    verbraucht = nachher[0] - vorher[0] if vorher and nachher else None
    bericht = {"id": spec["id"], "modell": spec["modell"], "probe": a.probe, "kapitel": [k["nr"] for k in kapitel], "zeichen_text": zeichen,
               "konto_vorher": vorher[0] if vorher else None, "konto_nachher": nachher[0] if nachher else None, "verbraucht": verbraucht,
               "konto_grenze": nachher[1] if nachher else None,
               "sekunden": round(sum(z["sekunden"] for z in zeilen), 1), "einstellungen": zeilen, "fehler": fehler}
    (ARBEIT / "bericht.json").write_text(json.dumps(bericht, ensure_ascii=False, indent=1), encoding="utf-8")
    (ARBEIT / "auftrag.json").write_text(json.dumps({"id": spec["id"], "abschnitte": auftrag, "zeichen": zeichen}, ensure_ascii=False, indent=1), encoding="utf-8")
    (ARBEIT / "zeiten.json").write_text(json.dumps(zeiten, ensure_ascii=False), encoding="utf-8")
    zeile = (f"doku-stimme {spec['id']}: {len(zeilen)} Einstellungen, {bericht['sekunden']} s, {zeichen} Zeichen Text, "
             + (f"laut Konto verbraucht: {verbraucht} (Stand {nachher[0]} von {nachher[1]})" if nachher and vorher else "Kontostand nicht lesbar")
             + (f" · FEHLER: {fehler}" if fehler else ""))
    print(zeile)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write(zeile + "\n")
    return 1 if fehler else 0


if __name__ == "__main__":
    sys.exit(main())
