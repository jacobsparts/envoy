<p align="center">
  <picture>
    <img src="static/icon.svg" width="128" alt="envoy icon"/>
  </picture>
</p>

<h1 align="center">envoy</h1>

<p align="center">
  A terminal emulator with a built-in voice &amp; text AI agent.<br>
  Runs as a <strong>web app</strong> / PWA.
</p>

![envoy app](static/screenshot.png)

---

## Features

- **Full terminal emulation** &mdash; xterm.js with 256-color support, scrollback, and bracketed paste
- **Multi-tab sessions** &mdash; open, close, and switch between independent terminal tabs
- **Voice agent** &mdash; hold a button and talk; the agent sees your terminal, runs commands, and speaks back
- **Text agent** &mdash; type a message instead; same capabilities, no microphone needed
- **Dictation** &mdash; voice-to-text transcription pasted directly into the terminal
- **Drag-and-drop file upload** &mdash; drop a file onto the terminal and its path is inserted at the cursor
- **Aliases** &mdash; map URL paths to shell commands via `aliases.conf`
- **PWA support** &mdash; installable from the browser with offline caching
- **Dark theme** &mdash; designed for extended terminal use

## Architecture

```
Browser  ──────────────►  Python HTTP server (server.py)
   │                             │
   ▼                             ▼
BrowserTransport             EnvoyService / PtyWorker
                               (runs shell processes and coordinates AI agent)

Python backend
  ├── app_core.py       PTY session management, file uploads
  ├── voice_chat.py     Gemini agent with terminal tools
  ├── speech.py         Local Phonon streaming TTS
  ├── agent.py          Gemini tool-calling runtime
  └── env_config.py     API key management
```

The browser frontend (`app.js`) talks to the Python runtime (`app_core.py`) over HTTP via `BrowserTransport`.

## Quickstart

```bash
uv venv .venv
uv pip install --python .venv/bin/python -r requirements-web.txt
python server.py
```

Open `http://localhost:8080/envoy/`

## API Keys

Voice and agent features require API keys. Set them as environment variables, in a `.env` file, or through the in-app settings dialog.

| Key | Required for |
|-----|-------------|
| `GOOGLE_API_KEY` | Voice & text agent (Gemini) |
| `INWORLD_API_KEY` | Dictation (STT) only |

All spoken responses use local Phonon TTS. No API key is needed for speech generation.

### Local server-side TTS (Phonon)

Install the Python speech runtime:

```bash
uv pip install --python .venv/bin/python ptts==0.4.0
```

Phonon is the only TTS backend and streams raw PCM to the browser. There is no
engine selector or cloud TTS fallback.

Phonon runs on the server CPU, not in the browser. The English Phonon 31m q8
model is downloaded from Hugging Face and cached on the server on first use;
subsequent requests reuse the loaded model. No browser inference libraries,
model downloads, CDN assets, or TTS API keys are needed. Agent features still
need their existing API keys.

`PHONON_VOICE` picks the voice (default `Juniper`); any name from the Phonon
voice catalog works — 100+ English voices such as `Harper`, `Zoey`, `Easton` —
and `PHONON_TTS_MODEL` overrides the model. Voices are fetched on first use
(~1 s, then cached in the model), and the configured voice is warmed up when the
model loads, so switching tabs mid-reply never stalls. A `/ws/tts` request may
also send its own `voice`, which overrides the setting for that utterance.

Generation runs concurrently across requests (verified: parallel utterances
neither error nor truncate and run at single-stream speed); only model loading
and voice registration are serialized. Supported Linux x86_64 wheels require
AVX2/FMA/F16C; other CPUs may need a source build (see the upstream Phonon
Python guide).

**Phonon needs the project virtualenv.** Install and run the server with
`.venv/bin/python server.py`; the system `python3` does not have `ptts`, and
`/ws/tts` will answer `Phonon requires: uv pip install ...`. When running as a
service, point `ExecStart` at the venv interpreter:

```ini
ExecStart=/home/jacob/envoy/.venv/bin/python /home/jacob/envoy/server.py
```

The terminal itself works without any keys configured.

## Keyboard Shortcuts

| Shortcut | Action |
|----------|--------|
| `Ctrl+T` | New tab |
| `Ctrl+W` | Close tab |
| `Ctrl+Tab` | Next tab |
| `Ctrl+\` | Toggle toolbar |
| `Ctrl+Shift+Space` | Dictation |
| `Ctrl+Shift+A` | Voice agent |
| `Ctrl+Shift+E` | Text agent / paste editor |
| `Ctrl+Shift+0` / `+` / `-` | Reset / increase / decrease font size |

## License

MIT
