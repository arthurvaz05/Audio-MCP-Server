#!/usr/bin/env python3
"""Background watcher: auto-record Teams meetings (Granola-style).

Polls for an active Teams or Chrome call; when one starts and nothing else is recording
(recorder lock), records it and shows a macOS notification. Runs as a
LaunchAgent (com.monkai.meeting-watcher).
"""
import datetime
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import recorder

POLL_SECONDS = 10
VENV_PYTHON = "/Users/arthurvaz/Audio-MCP-Server/.venv/bin/python3"
CLAUDE_BIN = "/Users/arthurvaz/.local/bin/claude"
ATAS_DIR = "/Users/arthurvaz/Desktop/Monkai/Assistente/data/atas"
EMAIL_TO = "arthur.vaz@monkai.com.br"
ATAS_MEMORY = "/Users/arthurvaz/Desktop/Monkai/Assistente/scripts/atas_memory.py"
ASSISTENTE_PY = "/Users/arthurvaz/Desktop/Monkai/Assistente/.venv/bin/python3"
# Teams opens media sockets for ~20s on pre-join/ringing/device test (measured
# 2026-11-11: 38 of 187 triggers ended under 100s). Below this it is a blip.
MIN_MEETING_SECONDS = 60
MIN_UNIQUE_WORDS = 30  # measured: real meetings 252-1368 unique words, blips 4-6

logger = logging.getLogger("watcher")


def notify(message: str, subtitle: str = "", open_path: str = "", alert: str = "") -> None:
    """Notification via terminal-notifier (own app identity — allow it in
    Focus/DND to see banners during meetings; click opens the recordings
    folder). Falls back to osascript if terminal-notifier is missing.

    alert: detail text; when set the failure is ALSO emailed (email_alert),
    because a banner during a call is easy to miss and a lost meeting is not."""
    if alert and not email_alert(message, alert):
        message = "[email de alerta falhou, veja meeting-watcher.log] " + message
    cmd = ["terminal-notifier", "-title", "Gravador de Reunião",
           "-message", message, "-sound", "default"]
    if subtitle:
        cmd += ["-subtitle", subtitle]
    if open_path:
        cmd += ["-open", f"file://{open_path}"]
    try:
        subprocess.run(cmd, check=False, capture_output=True, timeout=10)
    except FileNotFoundError:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{message}" with title "Gravador de Reunião"'],
            check=False, capture_output=True,
        )


def email_alert(subject: str, body: str) -> bool:
    """Failure alert by email (same headless Claude + ms365 path as the ata).
    A lost meeting must never be silent: the banner alone is easy to miss."""
    prompt = (f"Envie um email via mcp__ms365__send-mail para {EMAIL_TO}, "
              f"assunto \"[ALERTA gravador] {subject}\", corpo HTML com o texto abaixo "
              f"(paragrafos em <p>). Responda apenas OK.\n\n{body}")
    try:
        result = subprocess.run(
            [CLAUDE_BIN, "-p", prompt, "--allowedTools", "mcp__ms365__send-mail"],
            capture_output=True, text=True, timeout=300, cwd="/Users/arthurvaz",
            env={**os.environ, "PATH": os.environ.get("PATH", "") + ":/Users/arthurvaz/.local/bin"},
        )
    except subprocess.TimeoutExpired:
        logger.exception("alert email timed out: %s", subject)
        return False
    logger.info("alert email (rc=%d): %s", result.returncode, subject)
    return result.returncode == 0


def transcribe(wav_path: str, robust: bool = False) -> str | None:
    """Transcribe locally in a subprocess (frees the ~1.5 GB model RAM on exit;
    no MCP tool timeout). Returns transcript path or None.

    robust: condition_on_previous_text=False, the standard cure for Whisper's
    repetition loop (one phrase repeated for the whole meeting). Slower and
    choppier, so it is only the retry when the first pass looks empty.
    """
    transcript_path = wav_path.rsplit(".", 1)[0] + "_transcript.txt"
    code = (
        "import mlx_whisper, sys\n"
        "r = mlx_whisper.transcribe(sys.argv[1], "
        "path_or_hf_repo='mlx-community/whisper-large-v3-turbo', language='pt', "
        f"condition_on_previous_text={not robust})\n"
        "lines = [f\"[{int(s['start']//60):02d}:{int(s['start']%60):02d}] "
        "{s['text'].strip()}\" for s in r['segments']]\n"
        "open(sys.argv[2], 'w', encoding='utf-8').write('\\n'.join(lines))\n"
    )
    result = subprocess.run([VENV_PYTHON, "-c", code, wav_path, transcript_path],
                            capture_output=True, text=True, timeout=1800)
    if result.returncode != 0:
        logger.error("transcription failed: %s", result.stderr[-500:])
        return None
    return transcript_path


def generate_ata(transcript_path: str, wav_name: str, minutes: float) -> str | None:
    """Headless Claude: name the meeting from the ms365 calendar, write the
    ata (with YAML frontmatter) and email it. Returns the ata file path on
    success, or None on failure."""
    prompt = f"""Voce e o assistente do Arthur. Uma reuniao acabou de ser gravada e transcrita automaticamente.

Transcript: {transcript_path} (gravacao {wav_name}, {minutes:.0f} min — o timestamp YYYYMMDD_HHMMSS no nome do arquivo e o inicio da gravacao).

Faca, sem pedir confirmacao:
1. Leia o transcript.
2. Busque no calendario ms365 (mcp__ms365__get-calendar-view) o evento que cobre o horario da gravacao; se achar, use o titulo dele como nome da reuniao; senao use "Reuniao" + data/hora.
3. Escreva a ata em portugues e salve em {ATAS_DIR}/YYYY-MM-DD_<nome-curto>.md (nome-curto em kebab-case, SEM espacos), seguindo EXATAMENTE este template — mesmos headings, mesma ordem, nada a mais nem a menos; secao sem conteudo recebe "Nenhum(a).":
---
titulo: <titulo do evento ou "Reuniao">
data: <YYYY-MM-DD HH:MM do inicio da gravacao>
cliente: <vivo|nestle|unidas|interno|outro>
produto: <produto MonkAI relacionado ou "geral">
participantes: [<nomes identificaveis no transcript>]
tags: [<3-8 tags do assunto>]
---

# Ata de Reunião — <titulo>

**Data/hora:** DD/MM/AAAA, HH:MM (duração ~NN min)
**Participantes:** <nomes ou "não identificados">
**Cliente/Produto:** <cliente> / <produto>

## Resumo

## Pontos discutidos

## Decisões

## Action items

## Próximos passos

Observacoes sobre o template: action items com responsavel em negrito ("- **Nome:** acao"); notas excepcionais (audio ruim, gravacao substituida) entram como blockquote "> Nota: ..." logo apos a linha Cliente/Produto, sem criar heading novo; subsecoes "### N. Titulo" dentro de "Pontos discutidos" sao permitidas em reunioes longas.
4. Gere a versao HTML da ata rodando: /Users/arthurvaz/Desktop/Monkai/Assistente/.venv/bin/python3 /Users/arthurvaz/Desktop/Monkai/Assistente/scripts/ata_to_html.py <caminho-da-ata.md> (escreve o .html ao lado e imprime o caminho; com --base64 imprime o conteudo do .html em base64).
5. Envie a ata por email para {EMAIL_TO} com o HTML em anexo:
   a. mcp__ms365__create-draft-email — assunto "Ata de Reuniao - <nome> - DD/MM/AAAA", corpo HTML bem formatado.
   b. mcp__ms365__add-mail-attachment no draft — name = "<nome-do-arquivo>.html", contentBytes = saida do script com --base64.
   c. mcp__ms365__send-draft-message.
   Se o anexo falhar, envie sem anexo via mcp__ms365__send-mail (a ata no corpo ja basta).
6. Responda APENAS com o caminho absoluto do arquivo da ata salvo (nada mais)."""
    try:
        result = subprocess.run(
            [CLAUDE_BIN, "-p", prompt, "--allowedTools",
             "Read,Write,"
             "Bash(/Users/arthurvaz/Desktop/Monkai/Assistente/.venv/bin/python3 /Users/arthurvaz/Desktop/Monkai/Assistente/scripts/ata_to_html.py:*),"
             "mcp__ms365__get-calendar-view,mcp__ms365__create-draft-email,"
             "mcp__ms365__add-mail-attachment,mcp__ms365__send-draft-message,mcp__ms365__send-mail"],
            capture_output=True, text=True, timeout=900,
            cwd="/Users/arthurvaz",  # projeto onde o MCP ms365 esta configurado
            env={**os.environ, "PATH": os.environ.get("PATH", "") + ":/Users/arthurvaz/.local/bin"},
        )
        logger.info("claude ata run (rc=%d): %s", result.returncode, result.stdout[-300:])
        if result.returncode != 0:
            return None
        m = re.search(r"(/\S+\.md)", result.stdout)
        return m.group(1) if m else None
    except subprocess.TimeoutExpired:
        logger.error("claude ata run timed out")
        return None


def announce_recording(wav_name: str, delay: float = MIN_MEETING_SECONDS) -> threading.Timer:
    """Show the 'Gravando' banner only once the call outlives a blip.

    Caller cancels the timer when the recording ends, so blips stay silent.
    """
    timer = threading.Timer(delay, notify, args=(f"Gravando: {wav_name}",), kwargs={
        "subtitle": "Salvando em ~/Recordings (clique para abrir)",
        "open_path": str(recorder.RECORDINGS_DIR)})
    timer.daemon = True
    timer.start()
    return timer


def has_speech(transcript_path: str) -> bool:
    """True when the transcript holds real dialogue rather than silence.

    Whisper hallucinates filler on a silent track ('Abertura', 'Fim', empty
    segments), so neither line count nor duration proves speech — vocabulary
    size does. A meeting that never happened repeats a handful of words.
    """
    words: set[str] = set()
    for line in Path(transcript_path).read_text(encoding="utf-8").splitlines():
        text = re.sub(r"^\[\d+:\d+\]\s*", "", line).strip()
        words.update(w.lower() for w in text.split())
    return len(words) >= MIN_UNIQUE_WORDS


TAP_SILENT_PEAK = 0.001
TAP_SILENT_MESSAGE = ("Áudio da call não foi capturado — confira a permissão "
                      "Gravação de Áudio do Sistema")


def tap_was_silent(st: dict) -> bool:
    """Process-tap capture with no call-side signal (permission missing or helper died)."""
    return st.get("capture") == "tap" and (st.get("tap_peak") or 0) < TAP_SILENT_PEAK


# ponytail: peak threshold, not VAD. Speech peaks 0.3-0.9; Teams ICE blips (no
# call audio) sit near 0. Upgrade to RMS/VAD if ringtones start keeping audio.
CALL_AUDIBLE_PEAK = 0.05
NO_SPEECH_KEPT_MESSAGE = ("Reunião com áudio mas transcrição vazia — áudio "
                          "mantido em ~/Recordings, peça a ata no Claude")


def call_had_audio(st: dict) -> bool:
    """The call side carried real sound, so an empty transcript is a Whisper
    failure, not a phantom call. BlackHole reports no peak: unknown counts as
    audible, because losing a meeting costs more than one extra notification."""
    if st.get("capture") != "tap":
        return True
    return (st.get("tap_peak") or 0) >= CALL_AUDIBLE_PEAK


def process_recording(wav_path: str, seconds: float, tap_silent: bool = False,
                      had_audio: bool = False) -> None:
    """Post-meeting pipeline: transcribe -> speech check -> delete audio -> ata + email.

    tap_silent: the call side was not captured; the mic-only ata is still
    produced, but the user is warned to fix the System Audio permission.
    had_audio: the call side carried sound (call_had_audio). An empty transcript
    then means Whisper failed: retry once robustly, and if it is still empty
    KEEP the audio and transcript instead of discarding (2026-12-14: a 35 min
    Vivo meeting, peak 0.81, was transcribed as 'no speech' and lost).
    """
    transcript_path = transcribe(wav_path)
    if not transcript_path:
        notify("Falha na transcrição — áudio mantido em ~/Recordings",
              alert=f"A transcrição falhou. O áudio foi mantido em {wav_path}. "
              "Peça a ata no Claude (/ops:assistente).", open_path=str(recorder.RECORDINGS_DIR))
        return
    if had_audio and not has_speech(transcript_path):
        logger.warning("no speech in %s despite call audio — retrying robust", transcript_path)
        transcript_path = transcribe(wav_path, robust=True) or transcript_path
        if not has_speech(transcript_path):
            logger.error("no speech in %s despite call audio — audio KEPT: %s",
                         transcript_path, wav_path)
            notify(NO_SPEECH_KEPT_MESSAGE,
                  alert=f"Reunião de {seconds / 60:.0f} min com áudio da call, mas a transcrição "
                  f"saiu vazia mesmo após retry. Áudio mantido: {wav_path}. "
                  f"Transcript: {transcript_path}. Peça a ata no Claude (/ops:assistente).", open_path=str(recorder.RECORDINGS_DIR))
            return
    if tap_silent:
        # Before the speech check: in a listen-only meeting the missing call audio
        # is exactly why there is no speech, so the discard below must not hide it.
        logger.error("process tap captured no call audio (only the mic) for %s", wav_path)
        notify(TAP_SILENT_MESSAGE,
              alert="O lado da call não foi capturado (só o microfone). Confira a permissão "
              "Gravação de Áudio do Sistema do python3.11.", open_path=str(recorder.RECORDINGS_DIR))
    if not has_speech(transcript_path):
        # Teams opens the same media sockets when merely gathering ICE candidates
        # (pre-join, ringing, device test), so the recorder cannot tell those from
        # a real call. Silence is the only honest proof: drop it, no ata, no email.
        logger.info("no speech in %s — discarded", transcript_path)
        os.unlink(transcript_path)
        os.unlink(wav_path)
        return
    os.unlink(wav_path)  # transcript is the artifact; meeting audio is sensitive
    logger.info("speech confirmed in %s (audio deleted)", transcript_path)
    ata_path = generate_ata(transcript_path, Path(wav_path).name, seconds / 60)
    if ata_path:
        try:
            subprocess.run([ASSISTENTE_PY, ATAS_MEMORY, "ingest", ata_path],
                           capture_output=True, text=True, timeout=120, check=True)
            logger.info("ata indexed in grkmemory: %s", ata_path)
        except Exception:
            logger.exception("ata memory ingest failed (reindex later recovers)")
        notify(f"Reunião concluída ({seconds / 60:.0f} min) — ata enviada por email ✉️",
               subtitle=EMAIL_TO, open_path=ATAS_DIR)
    else:
        notify("Transcrição pronta, mas a ata/email falhou — peça a ata no Claude",
              alert=f"A ata não foi gerada. Transcript salvo em {transcript_path}. "
              "Peça a ata no Claude (/ops:assistente).", open_path=str(recorder.RECORDINGS_DIR))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logger.info("meeting watcher started (poll every %ss)", POLL_SECONDS)
    logger.info("process tap helper: %s", recorder.ensure_tap_helper() or "unavailable (BlackHole only)")
    positives = 0  # consecutive polls seeing a call — Teams blips open sockets
    while True:    # for ~10s without a real call; require 2 (~20s) to start
        try:
            if recorder.LOCK_FILE.exists() or not recorder.is_in_call():
                positives = 0
            else:
                positives += 1
            if positives >= 2:
                positives = 0
                name = "reuniao_" + datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
                rec = recorder.MeetingRecorder(name=name, auto_stop=True)
                error = rec.start()
                if error:
                    logger.error("could not start recording: %s", error)
                    notify(f"Erro ao gravar reunião: {error[:80]}",
                          alert=f"Não foi possível iniciar a gravação: {error}")
                    time.sleep(60)  # don't spam on persistent config errors
                    continue
                logger.info("recording started: %s", rec.wav_path)
                banner = announce_recording(rec.wav_path.name)
                rec.join()  # recording auto-stops when the call ends
                banner.cancel()
                st = rec.status()
                logger.info("recording finished: %s", st)
                if st["state"] == "done" and st["seconds"] > MIN_MEETING_SECONDS:
                    # ponytail: pipeline inline — watcher pausa o polling durante
                    # transcricao/ata (reunioes simultaneas nao existem p/ 1 pessoa)
                    process_recording(str(rec.wav_path), st["seconds"],
                                      tap_silent=tap_was_silent(st),
                                      had_audio=call_had_audio(st))
                elif st["state"] == "done":
                    # blip/entrada-e-saida: sem conteudo de reuniao — descartar quieto
                    logger.info("short recording (%.0fs) discarded", st["seconds"])
                    os.unlink(rec.wav_path)
                elif st["state"] == "error":
                    notify(f"Gravação falhou: {(st['error'] or '')[:80]}",
                          alert=f"A gravação da reunião falhou: {st['error']}. Status: {st}")
        except Exception:
            logger.exception("watcher loop error")
            time.sleep(60)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
