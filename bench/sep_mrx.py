"""Run MRX (dialogue / music / effects, MERL) on the mixture set, chunked, and write stems for score.py / leak.py.

Model: bench/models/mrx/mrx.int8.onnx  (https://huggingface.co/audiojs/mrx)
Pipeline, as described on that model card (verify against the card if results look wrong):
  - model rate 44.1 kHz; input loudness set to -27 LUFS, stems scaled back afterwards
  - three magnitude STFTs: Hann (periodic) windows 1024 / 2048 / 8192, hop 256, scaled by 1/sqrt(n),
    centered with reflect padding   -> inputs mag_1024 [B,513,T], mag_2048 [B,1025,T], mag_8192 [B,4097,T]
  - outputs mask_1024/2048/8192 [B,3,F,T]; source order (music, speech, sfx)
  - each source = sum over the three resolutions of iSTFT(mask * complex STFT)

Because MRX is not a streaming model, audio is processed in chunks with a linear cross-fade.
The chunk length is the algorithmic latency a live version would have (you need the whole chunk first).

Usage (from the repo root, with bench/.venv):
  .\\bench\\.venv\\Scripts\\python.exe bench\\sep_mrx.py --chunk 4 --overlap 1          -> out/mrx_c4_o1 and out/mrx_c4_o1_resid
  .\\bench\\.venv\\Scripts\\python.exe bench\\sep_mrx.py --selftest                      -> checks the DSP without the model
Writes bench/out/<name>/<id>/{speech,music}.wav at 48 kHz and timing.json.
  <name>        speech = MRX dialogue,  music = MRX music + MRX effects  (the product's "Music" = everything not speech)
  <name>_resid  speech = MRX dialogue,  music = mix - speech             (how the other systems define music)
"""
import argparse
import json
import os
import time
from math import gcd

import numpy as np
from scipy.signal import get_window, resample_poly

HERE = os.path.dirname(os.path.abspath(__file__))
MIX = os.path.join(HERE, "audio", "mix")
OUT = os.path.join(HERE, "out")
MODEL = os.path.join(HERE, "models", "mrx", "mrx.int8.onnx")
SR = 48000          # bench sample rate
MODEL_SR = 44100    # MRX sample rate
HOP = 256
NFFTS = (1024, 2048, 8192)
MUSIC, SPEECH, SFX = 0, 1, 2   # mask source order from the model card
TARGET_LUFS = -27.0


def resample(x, a, b):
    if a == b:
        return x.astype(np.float32)
    g = gcd(a, b)
    return resample_poly(x, b // g, a // g).astype(np.float32)


# ---------------------------------------------------------------- STFT / iSTFT (numpy, matches the model card's description)
def stft(x, n):
    """Complex STFT: periodic Hann, hop 256, scaled 1/sqrt(n), centered with reflect padding. Returns [n/2+1, T]."""
    win = get_window("hann", n).astype(np.float64)  # periodic
    xp = np.pad(x.astype(np.float64), (n // 2, n // 2), mode="reflect")
    t = 1 + (len(xp) - n) // HOP
    idx = np.arange(n)[None, :] + HOP * np.arange(t)[:, None]
    frames = xp[idx] * win
    return (np.fft.rfft(frames, axis=1) / np.sqrt(n)).T


def istft(spec, n, length):
    """Inverse of stft(): window-squared overlap-add normalisation, centre padding removed."""
    win = get_window("hann", n).astype(np.float64)
    t = spec.shape[1]
    frames = np.fft.irfft(spec.T * np.sqrt(n), n=n, axis=1) * win
    total = n + HOP * (t - 1)
    y = np.zeros(total)
    w = np.zeros(total)
    for i in range(t):
        s = i * HOP
        y[s:s + n] += frames[i]
        w[s:s + n] += win * win
    y = y / np.maximum(w, 1e-8)
    return y[n // 2:n // 2 + length].astype(np.float32)


# ---------------------------------------------------------------- model wrapper
class Mrx:
    def __init__(self, threads=4, stub=False):
        self.stub = stub
        if stub:
            return
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        self.s = ort.InferenceSession(MODEL, so, providers=["CPUExecutionProvider"])

    def masks(self, mags):
        """mags: {1024: [513,T], 2048: [1025,T], 8192: [4097,T]} -> {n: [3,F,T]}"""
        if self.stub:  # self-test: each source gets 1/3 of every resolution, so each stem should equal the input
            return {n: np.full((3,) + m.shape, 1.0 / 3.0, np.float32) for n, m in mags.items()}
        feed = {f"mag_{n}": m[None].astype(np.float32) for n, m in mags.items()}
        out = self.s.run(None, feed)
        names = [o.name for o in self.s.get_outputs()]
        by = dict(zip(names, out))
        return {n: by[f"mask_{n}"][0] for n in NFFTS}

    def separate_chunk(self, x):
        """x: mono float32 at 44.1 kHz -> [3, len(x)] stems (music, speech, sfx)."""
        specs = {n: stft(x, n) for n in NFFTS}
        masks = self.masks({n: np.abs(s).astype(np.float32) for n, s in specs.items()})
        stems = np.zeros((3, len(x)), np.float32)
        for src in range(3):
            for n in NFFTS:
                stems[src] += istft(masks[n][src] * specs[n], n, len(x))
        return stems


def separate_long(model, x, chunk, overlap):
    """Chunked processing with a linear cross-fade. chunk/overlap in samples at the model rate."""
    if len(x) <= chunk:
        return model.separate_chunk(x), [0.0]
    step = chunk - overlap
    out = np.zeros((3, len(x)), np.float64)
    wsum = np.zeros(len(x))
    times = []
    starts = list(range(0, max(1, len(x) - overlap), step))
    for s in starts:
        seg = x[s:s + chunk]
        if len(seg) < chunk // 2 and s > 0:
            break
        w = np.ones(len(seg))
        ov = min(overlap, len(seg))
        if ov > 0:
            ramp = (np.arange(ov) + 0.5) / ov
            if s > 0:
                w[:ov] = ramp                      # fade in over the overlap with the previous chunk
            if s + chunk < len(x):
                w[-ov:] = np.minimum(w[-ov:], ramp[::-1])   # fade out into the next chunk
        t0 = time.perf_counter()
        st = model.separate_chunk(seg)
        times.append(time.perf_counter() - t0)
        out[:, s:s + len(seg)] += st * w
        wsum[s:s + len(seg)] += w
    return (out / np.maximum(wsum, 1e-8)).astype(np.float32), times


def loudness_gain(x44):
    """Gain that sets the clip to -27 LUFS (as upstream does). Returns 1.0 if loudness can't be measured."""
    import pyloudnorm as pyln
    try:
        lufs = pyln.Meter(MODEL_SR).integrated_loudness(x44.astype(np.float64))
    except Exception:
        return 1.0
    if not np.isfinite(lufs):
        return 1.0
    return float(10 ** ((TARGET_LUFS - lufs) / 20))


def run_one(model, mix48, chunk_s, overlap_s, use_lufs):
    x = resample(mix48, SR, MODEL_SR)
    g = loudness_gain(x) if use_lufs else 1.0
    chunk, ov = int(chunk_s * MODEL_SR), int(overlap_s * MODEL_SR)
    stems, times = separate_long(model, x * g, chunk, ov)
    stems = stems / g
    n = len(mix48)
    fit = lambda y: (y[:n] if len(y) >= n else np.pad(y, (0, n - len(y)))).astype(np.float32)
    s48 = [fit(resample(s, MODEL_SR, SR)) for s in stems]
    speech = s48[SPEECH]
    music_full = s48[MUSIC] + s48[SFX]
    dur = len(mix48) / SR
    t_total = float(np.sum(times))
    st = {"chunk_s": chunk_s, "overlap_s": overlap_s, "lufs_norm": bool(use_lufs),
          "per_chunk_ms_median": 1e3 * float(np.median(times)), "audio_s": dur, "wall_s": t_total,
          "rtf": t_total / dur, "algorithmic_latency_ms": chunk_s * 1e3}
    return speech, music_full, st


def selftest():
    """No model needed: checks STFT/iSTFT, chunking + cross-fade and resampling are transparent."""
    rng = np.random.default_rng(0)
    t = np.arange(MODEL_SR * 9) / MODEL_SR
    from scipy.signal import butter, sosfilt
    noise = sosfilt(butter(6, 15000, fs=MODEL_SR, output="sos"), rng.standard_normal(len(t)))  # speech/music have ~no energy above 15 kHz
    x = (0.3 * np.sin(2 * np.pi * 440 * t) + 0.1 * noise).astype(np.float32)
    snr = lambda a, b: 10 * np.log10(np.sum(b ** 2) / (np.sum((a - b) ** 2) + 1e-20))
    for n in NFFTS:
        r = istft(stft(x[:30000], n), n, 30000)
        print(f"STFT/iSTFT round trip n={n}: {snr(r, x[:30000]):.1f} dB")
        assert snr(r, x[:30000]) > 60
    m = Mrx(stub=True)
    for chunk_s, ov_s in ((2.0, 0.5), (4.0, 1.0), (1.0, 0.25), (20.0, 1.0)):
        stems, _ = separate_long(m, x, int(chunk_s * MODEL_SR), int(ov_s * MODEL_SR))
        worst = min(snr(stems[i], x) for i in range(3))
        print(f"chunked pass-through chunk={chunk_s}s overlap={ov_s}s: worst stem {worst:.1f} dB vs input")
        assert worst > 55, "chunk cross-fade is not transparent"
    mix48 = resample(x, MODEL_SR, SR)
    sp, mu, st = run_one(m, mix48, 2.0, 0.5, use_lufs=False)
    print(f"48k -> 44.1k -> chunks -> 48k: speech {snr(sp, mix48):.1f} dB, music {snr(mu, mix48 * 2):.1f} dB (music = music+sfx = 2x input in this stub)")
    assert snr(sp, mix48) > 40
    print("SELFTEST OK (DSP only: this does NOT test the model itself)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chunk", type=float, default=4.0, help="chunk length in seconds (= algorithmic latency)")
    ap.add_argument("--overlap", type=float, default=1.0, help="cross-fade overlap in seconds")
    ap.add_argument("--name", default=None, help="output system name (default mrx_c<chunk>_o<overlap>)")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--no-lufs", action="store_true", help="skip the -27 LUFS input normalisation")
    ap.add_argument("--limit", type=int, default=0, help="only the first N mixtures (quick test)")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if a.overlap >= a.chunk:
        raise SystemExit("--overlap must be smaller than --chunk")
    import soundfile as sf
    name = a.name or f"mrx_c{a.chunk:g}_o{a.overlap:g}"
    idx = json.load(open(os.path.join(MIX, "index.json")))
    if a.limit:
        idx = idx[:a.limit]
    model = Mrx(threads=a.threads)
    stats = []
    for item in idx:
        mix, _ = sf.read(os.path.join(MIX, item["id"], "mix.wav"), dtype="float32")
        if mix.ndim > 1:
            mix = mix.mean(axis=1)
        speech, music_full, st = run_one(model, mix, a.chunk, a.overlap, not a.no_lufs)
        for sysname, music in ((name, music_full), (name + "_resid", mix - speech)):
            d = os.path.join(OUT, sysname, item["id"])
            os.makedirs(d, exist_ok=True)
            sf.write(os.path.join(d, "speech.wav"), speech, SR, subtype="FLOAT")
            sf.write(os.path.join(d, "music.wav"), music, SR, subtype="FLOAT")
        ref_s = sf.read(os.path.join(MIX, item["id"], "speech.wav"), dtype="float32")[0].astype(np.float64)
        ref_m = sf.read(os.path.join(MIX, item["id"], "music.wav"), dtype="float32")[0].astype(np.float64)
        n = min(len(speech), len(ref_s))
        corr = lambda a, b: abs(np.corrcoef(a[:n], b[:n])[0, 1])
        if corr(speech, ref_s) < corr(speech, ref_m):
            print("  WARNING: the 'speech' stem correlates more with the true MUSIC than with the true speech. "
                  "The stem order (MUSIC, SPEECH, SFX at the top of this file) or the preprocessing is probably wrong.", flush=True)
        stats.append({"id": item["id"], **st})
        print(item["id"], {k: round(v, 3) if isinstance(v, float) else v for k, v in st.items()}, flush=True)
    for sysname in (name, name + "_resid"):
        json.dump(stats, open(os.path.join(OUT, sysname, "timing.json"), "w"), indent=1)
    print(f"\nwrote bench/out/{name} and bench/out/{name}_resid")


if __name__ == "__main__":
    main()
