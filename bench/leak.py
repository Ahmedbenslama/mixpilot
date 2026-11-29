"""Leakage when a stem is muted. Complements score.py (SI-SDRi hides this).

For each mixture and system (bench/out/<system>/<id>/{speech,music}.wav) with ground truth speech_ref / music_ref:
  mute_speech_leak_db : speech left in the MUSIC stem   = 20*log10(|a|),  a = <music_est, speech_ref> / <speech_ref, speech_ref>
                        (what you still hear of the voice when Speech is at 0%).  More negative is better.
  mute_music_leak_db  : music left in the SPEECH stem   = 20*log10(|b|),  b = <speech_est, music_ref> / <music_ref, music_ref>
                        (what you still hear of the music when Music is at 0%).   More negative is better.
Reference: -20 dB means the muted-away source is still present at 10% of its original amplitude.
Caveat: this only measures the part of the leak that is linearly correlated with the true source. Distorted or
smeared leftovers (musical-noise artefacts) are not captured, so always confirm by ear.

Usage: python leak.py sys1 [sys2 ...]        -> prints a table (mean over mixtures), writes out/leak.json
"""
import json
import os
import sys

import numpy as np
import soundfile as sf

HERE = os.path.dirname(os.path.abspath(__file__))
MIX = os.path.join(HERE, "audio", "mix")
OUT = os.path.join(HERE, "out")
EPS = 1e-9


def load(p):
    return sf.read(p, dtype="float32")[0].astype(np.float64)


def leak_db(est, ref):
    est = est - est.mean()
    ref = ref - ref.mean()
    a = np.dot(est, ref) / (np.dot(ref, ref) + EPS)
    return 20 * np.log10(abs(a) + EPS)


def main(systems):
    idx = json.load(open(os.path.join(MIX, "index.json")))
    rows = []
    for item in idx:
        d = os.path.join(MIX, item["id"])
        sp, mu = load(f"{d}/speech.wav"), load(f"{d}/music.wav")
        for s in systems:
            e = os.path.join(OUT, s, item["id"])
            if not os.path.exists(e):
                continue
            es, em = load(f"{e}/speech.wav"), load(f"{e}/music.wav")
            n = min(len(es), len(sp))
            rows.append({**item, "system": s,
                         "mute_speech_leak_db": leak_db(em[:n], sp[:n]),
                         "mute_music_leak_db": leak_db(es[:n], mu[:n])})
    json.dump(rows, open(os.path.join(OUT, "leak.json"), "w"), indent=1, default=float)

    def agg(f):
        sel = [r for r in rows if f(r)]
        return {s: (np.mean([r["mute_speech_leak_db"] for r in sel if r["system"] == s]),
                    np.mean([r["mute_music_leak_db"] for r in sel if r["system"] == s]))
                for s in systems if any(r["system"] == s for r in sel)}

    groups = [("ALL", lambda r: True)]
    groups += [(f"SMR {v:+d} dB", (lambda v: lambda r: r["smr_db"] == v)(v)) for v in (10, 5, 0, -5)]
    groups += [("instrumental", lambda r: r["kind"] != "vocal"), ("sung vocals", lambda r: r["kind"] == "vocal")]
    w = 30
    print(f"{'group':<14}" + "".join(f"{s:>{w}}" for s in systems))
    print(f"{'':<14}" + "".join(f"{'spch-in-mus / mus-in-spch':>{w}}" for _ in systems))
    for name, f in groups:
        a = agg(f)
        print(f"{name:<14}" + "".join((f"{a[s][0]:>14.1f} / {a[s][1]:>6.1f} dB".rjust(w) if s in a else f"{'-':>{w}}") for s in systems))
    print("\nlower (more negative) = less leakage")


if __name__ == "__main__":
    main(sys.argv[1:])
