# Form Helper

A desktop app (Python + Tkinter) that suggests answers to a Google Form you made, using
your textbook and a recording of the form's listening video. It uses Claude for the answers
and Whisper (on your own computer) for the transcript.

It **never submits or fills in the form**. You read each suggestion, check it, and type the
answer into the form yourself.

## What it does

1. **Questions**: paste the form's URL and click **Load form**. The app reads the public
   viewform page (the `FB_PUBLIC_LOAD_DATA_` data in it) and lists every question with its
   type and options: short answer, paragraph, multiple choice, checkboxes, dropdown (linear
   scales become multiple choice; each grid row becomes its own question). If loading fails,
   click **Paste questions…** and type or paste them in (the format is explained in that window).
   **Forms that need sign-in** (for example ones that record your email) can't be downloaded
   by the app. Open the form in your browser while signed in, save the page with Ctrl+S / Cmd+S,
   and click **Open saved page…**. That one file holds every page of the form, including the
   ones behind **Next**. Questions about you (name, student ID, email) are marked **Skip**, are
   never sent to Claude, and are left for you to fill in.
2. **Textbook**: pick a PDF, DOCX or TXT file. If it is under the token limit (150,000 by
   default, about 600,000 characters) the whole book is sent with every question and cached,
   so later questions cost much less. Longer books are split into chunks and each question
   gets the 6 most relevant chunks (BM25 keyword scoring).
   **Page references and scanned books:** when a question or its form section mentions a
   page (`p.74`, `pp. 74-75`, `74쪽`), that page and the next one are cut out of the PDF and
   sent to Claude as a PDF it can see, pictures included. This is how option labels like
   "1)"–"4)" get matched to the numbered pictures in the book. A scanned PDF with no text
   layer works this way only. Because a book's printed page numbers rarely match the PDF's
   page count, enter one pair on the Textbook tab ("printed page 65 is PDF page 75"); the app
   remembers it for that file.
3. **Listening**: click **Start listening**, play the video out loud, click **Stop**. The
   audio is transcribed locally with faster-whisper (model `base` by default). The transcript
   is editable, so fix any misheard words. Questions marked **Listening** on the Questions tab
   get the transcript; questions in a form section with a video or with "listening" in its
   title are marked for you. Double-click a question (or select it and press Space) to toggle it.
4. **Answers**: click **Answer all** or **Answer selected**. For each question Claude returns
   an answer, explanation, source (page or quote) and confidence. Multiple-choice answers are
   limited to the form's options. Low-confidence answers are highlighted yellow, errors red.
   Each answer has a **Copy** button, and **Export all…** saves everything as Markdown or text.

## Setup

You need **Python 3.10 or newer** with Tkinter.

| System  | Tkinter | Microphone library (PortAudio) |
|---------|---------|--------------------------------|
| Windows | included with the python.org installer | included with `sounddevice` |
| macOS   | included with the python.org installer (Homebrew: `brew install python-tk`) | included with `sounddevice` |
| Linux   | `sudo apt install python3-tk` | `sudo apt install libportaudio2` |

Then, from this folder:

```bash
python -m venv .venv
```

```bash
source .venv/bin/activate        # Windows: .venv\Scripts\activate
```

```bash
pip install -r requirements.txt
```

**ffmpeg is not needed.** The app records raw audio and hands it straight to faster-whisper,
which does not call ffmpeg for that. The first transcription downloads the Whisper model
(about 150 MB for `base`), so it needs internet once.

### API key

Get an API key from the [Claude Console](https://platform.claude.com/) and either:

- set the environment variable before starting the app:

  ```bash
  export ANTHROPIC_API_KEY=sk-ant-...      # Windows PowerShell: $env:ANTHROPIC_API_KEY="sk-ant-..."
  ```

- or enter it in **Settings**. It is saved in `~/.form_helper/settings.json`, readable only
  by your user account, and is never logged or shown. The environment variable wins if both are set.

## Run

```bash
python app.py
```

On macOS, the first time you click **Start listening** the system asks for microphone
permission for your terminal (or Python). Allow it, then try again.

## Settings

| Setting | Default | Notes |
|---|---|---|
| Claude model | `claude-sonnet-5-5` | Any Claude model ID, e.g. `claude-opus-5-5` for harder questions. |
| Whisper model | `base` | `tiny` is fastest; `small`/`medium` are more accurate but slower. |
| Audio language | auto | e.g. `en`, `es`. Setting it helps with short clips. |
| Send whole textbook up to | 150,000 tokens | Larger books are chunked. Raise it to send more of the book (costs more per question). |
| Excerpts per question | 6 | Only used for chunked books. |

When the model is one of the current Claude 5-series models, requests use the API's
server-side refusal fallback: if the model declines a question, the API retries it on a
fallback model in the same call.

## Tests

```bash
python -m pytest
```

The tests cover the form parser (with a sample `FB_PUBLIC_LOAD_DATA_` page), manual entry,
textbook loading and chunk ranking, and the whole answer flow with a fake Claude client, so
they need no API key, microphone or network.

## Files

| File | What it does |
|---|---|
| `app.py` | The Tkinter window; runs network calls, recording and transcription in background threads. |
| `form_parser.py` | Fetches the form and parses `FB_PUBLIC_LOAD_DATA_`; parses hand-typed questions. |
| `textbook.py` | Extracts text from PDF/DOCX/TXT, chunks it and ranks chunks with BM25. |
| `audio.py` | Microphone recording (sounddevice) and local transcription (faster-whisper). |
| `answerer.py` | Builds prompts, calls Claude with a JSON schema, checks answers against the options, exports. |
