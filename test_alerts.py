"""Locks the never-lose-a-meeting guarantees (incident 2026-12-14: a 35 min Vivo
meeting, tap_peak 0.81, transcribed as 'no speech' -> audio and transcript deleted).
Run: .venv/bin/python3 test_alerts.py"""
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import watcher

email_alert = watcher.email_alert  # real one, before any stub below

SILENT = "[00:00] Abertura\n[00:30] Abertura\n[01:00] Fim\n"
REAL = "\n".join(f"[00:{i:02d}] palavra{i} distinta{i} conversa{i}" for i in range(20))

# --- call_had_audio: the exact status of the lost meeting must count as audible
assert watcher.call_had_audio({"capture": "tap", "tap_peak": 0.814}), "incident status"
assert not watcher.call_had_audio({"capture": "tap", "tap_peak": 0.0}), "ICE blip"
assert not watcher.call_had_audio({"capture": "tap", "tap_peak": None}), "helper died"
assert watcher.call_had_audio({"capture": "blackhole", "tap_peak": None}), "unknown -> keep"
print("call_had_audio tests passed")


def run(had_audio: bool, first: str, retry: str | None = None):
    """Pipeline with whisper/claude/banner/email stubbed at the boundary."""
    tmp = Path(tempfile.mkdtemp())
    wav = tmp / "reuniao.wav"
    wav.write_bytes(b"RIFF")
    txt = tmp / "reuniao_transcript.txt"
    calls = {"robust": 0, "ata": 0, "emails": [], "banners": []}

    def fake_transcribe(path, robust=False):
        calls["robust"] += robust
        txt.write_text(retry if robust else first, encoding="utf-8")
        return str(txt)

    def fake_ata(*a):
        calls["ata"] += 1
        return None

    watcher.transcribe = fake_transcribe
    watcher.generate_ata = fake_ata
    watcher.email_alert = lambda subject, body: calls["emails"].append(subject) or True
    real_run = watcher.subprocess
    watcher.subprocess = SimpleNamespace(run=lambda *a, **k: calls["banners"].append(a),
                                         TimeoutExpired=subprocess.TimeoutExpired)
    try:
        watcher.process_recording(str(wav), 2094, had_audio=had_audio)
    finally:
        watcher.subprocess = real_run
    return wav, txt, calls


# --- the incident: call had audio, Whisper returns filler twice -> KEEP + email
wav, txt, c = run(had_audio=True, first=SILENT, retry=SILENT)
assert wav.exists(), "audio must be kept when the call had sound"
assert txt.exists(), "transcript must be kept too"
assert c["robust"] == 1, "one robust retry before giving up"
assert watcher.NO_SPEECH_KEPT_MESSAGE in c["emails"], "user must get an alert email"
assert c["ata"] == 0

# --- robust retry recovers the meeting -> ata runs, audio deleted
wav, txt, c = run(had_audio=True, first=SILENT, retry=REAL)
assert c["robust"] == 1 and c["ata"] == 1
assert not wav.exists(), "speech confirmed -> sensitive audio deleted"

# --- phantom Teams call (no call audio, no speech) -> quiet discard, no email
wav, txt, c = run(had_audio=False, first=SILENT)
assert not wav.exists() and not txt.exists()
assert c["robust"] == 0 and c["emails"] == [], "phantom calls must not email"

# --- ata/email step failed -> alert email (ata stub returns None)
wav, txt, c = run(had_audio=True, first=REAL)
assert any("ata/email falhou" in s for s in c["emails"]), c["emails"]
assert txt.exists(), "transcript kept for a manual ata"
print("process_recording alert tests passed")

# --- email_alert builds a send-mail-only claude call to the MonkAI address
seen = {}
real_sub = watcher.subprocess
watcher.subprocess = SimpleNamespace(
    run=lambda cmd, **k: seen.update(cmd=cmd) or SimpleNamespace(returncode=0),
    TimeoutExpired=subprocess.TimeoutExpired)
assert email_alert("teste", "corpo") is True
assert seen["cmd"][seen["cmd"].index("--allowedTools") + 1] == "mcp__ms365__send-mail"
assert watcher.EMAIL_TO in seen["cmd"][2] and "[ALERTA gravador] teste" in seen["cmd"][2]
watcher.subprocess = SimpleNamespace(
    run=lambda cmd, **k: SimpleNamespace(returncode=1),
    TimeoutExpired=subprocess.TimeoutExpired)
assert email_alert("teste", "corpo") is False

# --- notify(alert=...) emails; a failed email is surfaced in the banner
banners = []
watcher.subprocess = SimpleNamespace(run=lambda cmd, **k: banners.append(cmd),
                                     TimeoutExpired=subprocess.TimeoutExpired)
watcher.email_alert = lambda s, b: False
watcher.notify("Falhou X", alert="detalhe")
assert "[email de alerta falhou" in banners[-1][banners[-1].index("-message") + 1]
sent = []
watcher.email_alert = lambda s, b: sent.append((s, b)) or True
watcher.notify("Só banner")
assert sent == [], "plain banners never email"
watcher.notify("Falhou Y", alert="detalhe Y")
assert sent == [("Falhou Y", "detalhe Y")]
watcher.subprocess = real_sub
print("email alert tests passed")
