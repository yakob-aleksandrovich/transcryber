# Configuration

All app settings live in **`config.yaml`**. Create it by copying
`config.example.yaml`. In Docker it is mounted read-only at `/app/config.yaml`.
It is **gitignored**, because it holds secrets and password hashes.

The only other settings are:

- the bundled MySQL's own credentials, in `.env` (only if you use the bundled
  MySQL, see below);
- two paths baked into the image: `DATA_DIR` and `HF_HOME`;
- `CONFIG_FILE`, to load the config from another path.

If `config.yaml` is missing, the app falls back to safe defaults: SQLite, no
admin, and a temporary `secret_key` (everyone is signed out on each restart; the
app logs a warning).

## Full example

```yaml
secret_key: "..."                 # session cookie signing; set a stable value
database_url: "sqlite:////app/data/transcryber.db"

whisper:
  model: small                    # tiny | base | small | medium | large-v3
  device: cpu                     # cpu | cuda
  compute_type: int8              # int8 (cpu) | float16 (gpu)
  beam_size: 5                    # lower = faster, slightly less accurate
  vad_filter: true                # skip silence; helps paragraph breaks

ollama:                           # optional, see below
  url: ""                         # e.g. http://ollama:11434

paragraphs:                       # see below
  embedding_model: ""             # e.g. bge-m3; empty = heuristic
  keep_alive: 5m

ocr:                              # text from images, see below
  languages: [eng, nld, spa, rus, kat]
  vision_model: ""                # optional Ollama vision model
  min_confidence: 60
  keep_alive: 5m

telegram:                         # optional, see below
  bot_token: ""

huggingface:
  token: ""                       # optional, see below

admin:                            # first admin, see user-management.md
  username: admin
  password_hash: "$2b$12$...."
```

## Secret key

`secret_key` signs the session cookie. Set a long random value and keep it
stable; if it changes, everyone is signed out. Generate one with either:

```bash
openssl rand -hex 32
python -c "import secrets; print(secrets.token_hex(32))"
```

## Database

Set `database_url` in `config.yaml`.

| Mode           | How to run                                   | `database_url`                                                     |
|----------------|----------------------------------------------|--------------------------------------------------------------------|
| SQLite         | `docker compose up -d --build`               | `sqlite:////app/data/transcryber.db` (the default)                 |
| Bundled MySQL  | `docker compose --profile bundled-db up -d --build` | `mysql+pymysql://transcryber:<MYSQL_PASSWORD>@db:3306/transcryber` |
| External MySQL | `docker compose up -d --build`               | `mysql+pymysql://user:pass@host:3306/transcryber`                  |

**SQLite** is the simplest: no extra container and no `.env`. It is a good fit
for a small team.

**Bundled MySQL** runs a MySQL 8 container next to the app:

1. `cp .env.example .env` and set `MYSQL_PASSWORD` and `MYSQL_ROOT_PASSWORD`.
2. Put the same `MYSQL_PASSWORD` in `database_url` in `config.yaml`.
3. Start with the `--profile bundled-db` flag. Without the flag, no database
   container runs. Use the same flag to stop it:
   `docker compose --profile bundled-db down`.

On startup the app waits and retries until the database is reachable, so the
start order is handled for you.

## Speech model

`whisper.model` picks the model size. Bigger models are more accurate but slower
and need more memory. The model is downloaded on the first transcription and
then cached in the `transcryber_models` volume.

| Model    | Download | Speed (CPU) | Use when…                            |
|----------|----------|-------------|--------------------------------------|
| tiny     | ~75 MB   | fastest     | quick drafts                         |
| base     | ~140 MB  | fast        | good balance                         |
| small    | ~460 MB  | moderate    | **default**, good accuracy           |
| medium   | ~1.5 GB  | slow        | better accuracy, enough RAM and time |
| large-v3 | ~3 GB    | slowest     | best accuracy; a GPU is advised      |

Other `whisper` settings:

- `device`: `cpu` (default) or `cuda` for an NVIDIA GPU.
- `compute_type`: `int8` for CPU, `float16` for GPU.
- `beam_size`: default 5. Lower is faster and slightly less accurate.
- `vad_filter`: default `true`. Finds the parts of the audio with speech and
  skips the silence before transcribing. The pauses it finds are used to place
  paragraph breaks. Set it to `false` if quiet speech is being left out of
  transcripts; paragraphs then follow the sentence count only.

The current model and device are shown at `/api/status`.

## Ollama (optional)

[Ollama](https://ollama.com) runs extra models for two optional features:
paragraph splitting with embeddings, and reading hard images with a vision
model. It runs as its own container; Transcryber only needs its URL.

```yaml
ollama:
  url: "http://ollama:11434"      # empty (the default) = no Ollama
```

The URL alone turns nothing on. Each feature uses Ollama only when its own
model is set: `paragraphs.embedding_model` and `ocr.vision_model`. So you can
set the URL and leave both features off, or turn on just one of them.

When Ollama is down or slow to answer, nothing breaks: paragraphs use the
heuristic, images keep Tesseract's text, and Transcryber tries Ollama again
after a minute.

**Older configs:** `paragraphs.ollama_url` and `ocr.ollama_url` still work when
`ollama.url` is not set, but they are deprecated (a warning is logged). There
is no default model any more: with only `paragraphs.ollama_url` set and no
`embedding_model`, paragraphs use the heuristic. To move to the new setting,
put the URL under `ollama.url`, remove the old keys, and set
`paragraphs.embedding_model: bge-m3` if you use embeddings.

## Paragraphs (optional)

Transcripts are shown and downloaded in paragraphs. There are two ways to find
the paragraph breaks:

- **Embeddings (recommended):** an embedding model finds the points where the
  topic or the speaker changes. This needs an [Ollama](https://ollama.com)
  server, which runs as its own container. Transcryber only needs its URL.
- **Heuristic (default):** a paragraph ends after a pause or after 6 sentences.
  It needs nothing extra, but the breaks often fall in odd places.

Settings, under `paragraphs:`:

- `embedding_model`: empty (the default) = use the heuristic. Set it (and
  [`ollama.url`](#ollama-optional)) to use embeddings. `bge-m3` is a good
  choice: a multilingual model (about 1.2 GB on disk and in memory while
  loaded). At startup Transcryber asks Ollama to download it if it is missing.
  This is done once and can take a few minutes.
- `keep_alive`: default `5m`. How long Ollama keeps the model in memory after
  the last request. `0` unloads it at once (each use then takes about 2 seconds
  longer); `-1` keeps it loaded.

How it works:

- The breaks are worked out **once**, right after transcription (about 2
  seconds for a few minutes of speech), and saved with the transcript.
- Transcripts made earlier get their breaks the first time they are opened.
- If Ollama is down, the heuristic is used, nothing is saved, and Transcryber
  tries again later (at most once a minute).
- If you change `embedding_model`, breaks are worked out again with the new
  model when a transcript is next opened.

For running Ollama, see [operations.md](operations.md#ollama-for-paragraphs).

## Text from images (OCR)

Upload an image (or send one to the Telegram bot) to get the text in it. The
text is saved in the transcript list, with a picture icon. The image itself is
deleted when the text is ready.

[Tesseract](https://github.com/tesseract-ocr/tesseract) is built into the
Docker image and always runs first. It is fast on a CPU and works well for
screenshots and printed documents. It is weak on handwriting and on photos of
text at an angle or on a busy background. Formats: PNG, JPEG, WebP, GIF, TIFF,
BMP, JPEG 2000. HEIC/AVIF (iPhone photos) are not supported; send them as JPEG.

Settings, under `ocr:`:

- `languages`: default `[eng, nld, spa, rus, kat]` (English, Dutch, Spanish,
  Russian, Georgian). Tesseract language codes, all used at the same time.
  Fewer languages make OCR faster. Only these five are in the image; to add one,
  add it to the `Dockerfile` (see the comment there) and rebuild.
- `vision_model`: empty (the default) = Tesseract only. The name of a vision
  model in Ollama (needs [`ollama.url`](#ollama-optional)). When Tesseract finds no text, or its average word confidence
  is below `min_confidence`, the vision model reads the image again and its
  text is used. Choose a model that is small enough for your memory and knows
  your languages. At startup Transcryber asks Ollama to download it if it is
  missing. On a CPU a vision model can take a minute or more per image.
- `min_confidence`: default `60` (0–100). Below this, Tesseract's text counts
  as poor and the vision model is asked (if there is one).
- `keep_alive`: default `5m`. How long Ollama keeps the vision model in memory
  after the last request.

If Ollama fails, Tesseract's text is kept.

In the viewer, **Paragraphs** joins the lines of each paragraph, and **Lines
as in image** keeps the lines as they are in the image. There are no subtitles
for text from an image.

## Telegram bot (optional)

Users can send a voice message, an audio file or a video to a Telegram bot.
The bot replies with the transcript, in paragraphs. A short transcript comes
back as a message; a long one (over about 4000 characters) comes back as a
`.txt` file. The transcript is also saved in the user's history in the web app.

Users can also send a picture (as a photo or as a file); the bot replies with
the text in it, with the lines as in the picture. Telegram makes photos smaller,
so pictures sent as a file give better OCR.

Set it up:

1. In Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot`
   and follow the steps. You get a **bot token**.
2. Put the token in `config.yaml` as `telegram.bot_token`. It is a secret: who
   has it controls the bot.
3. Restart the app. The log shows `Telegram bot @<name> is running`.
4. Each person who may use the bot sends it any message. The bot answers with
   their **Telegram ID** (a number). An admin enters it on that person's
   account under **Admin → Users** in the web app (or with
   `app.cli create-user --telegram-id`). It works at once, without a restart.

Good to know:

- Only users with a Telegram ID on their account can use the bot. Everyone
  else gets a polite refusal that shows their ID (see
  [user-management.md](user-management.md)).
- Each Telegram ID can belong to one user only.
- The bot asks Telegram for new messages itself ("long polling"), so the app
  needs **no public URL** and no open port. Only outgoing HTTPS to
  `api.telegram.org` is needed.
- Telegram lets a bot download files of **at most 20 MB**. The bot tells the
  user when a file is too big; bigger files go through the web app.
- Bot files wait in the same queue as web uploads (one file at a time).
- While a file is handled, the bot shows a silent status message: the place in
  the queue, then the percentage, updated about every 5 seconds. When the result
  is sent, the status message is deleted. If the app restarts during a job, the
  job is lost and its status message stays in the chat: send the file again.
- Only one running copy of the app may use a given bot token. A second copy, or
  a webhook set on the token, makes Telegram refuse the polling (the log shows
  an error with code 409).

## HuggingFace token (optional)

The default models are **public** and need no token. Set one only for
**gated or private models**, or to avoid anonymous download rate limits. Create a
read-only token at <https://huggingface.co/settings/tokens> and set it as
`huggingface.token` in `config.yaml`. The token value is never logged; only
whether one is set (visible at `/api/status`).
