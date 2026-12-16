# Running in production

## Security

- Set a strong, stable **`secret_key`** in `config.yaml`, and keep `config.yaml`
  private (it is gitignored by default).
- Transcripts are private per user, but this is a small app. It has no rate
  limiting, password reset or email verification. If you open it beyond a
  trusted network, put it behind HTTPS and consider adding those.
- Behind HTTPS, you may want to make the session cookie secure-only. This is set
  in `SessionMiddleware` in `app/main.py`.
- The app container runs as a nonroot user, with all Linux capabilities dropped
  (`cap_drop: ALL`) and `no-new-privileges`. The bundled MySQL deliberately keeps
  its default capabilities, because its entrypoint needs them to set up the data
  directory. Do not add `cap_drop: ALL` to the `db` service.

## Reverse proxy and upload size

The app listens on port 8000 over plain HTTP. For HTTPS, put a reverse proxy
(nginx, Caddy, Traefik, …) in front of it.

The app sets **no upload size limit**, and video files can be large. Your proxy
usually has its own limit. For example, nginx's `client_max_body_size` defaults
to 1 MB. Raise it to fit the files you expect:

```nginx
client_max_body_size 2G;
```

## Data and volumes

State is kept in **named Docker volumes**, not host directories:

| Volume                    | Contents                                         |
|---------------------------|--------------------------------------------------|
| `transcryber_data`        | SQLite database (if used) and uploads in progress |
| `transcryber_models`      | downloaded speech models                         |
| `transcryber_mysql-data`  | bundled MySQL data (if used)                     |

List them with `docker volume ls | grep transcryber`. `docker compose down -v`
**removes** them, including all users and transcripts.

To back up, back up `transcryber_data` (SQLite) or `transcryber_mysql-data` /
your external MySQL database. The models volume can always be downloaded again.

Uploaded files are deleted as soon as their transcription finishes, whether it
succeeded or failed. If the container stops in the middle of a job, that one
file can stay behind in the uploads folder.

### Why named volumes?

The container runs as nonroot (uid 65532). Named volumes take the image's
ownership on first use, so the app can write to them with no extra steps. A host
bind mount would be owned by root, and the app could not write to it. If you
prefer bind mounts, create the directories first and run
`chown -R 65532:65532` on them.

## Updating

```bash
git pull && docker compose up -d --build
```

When a new version changes the database, the app updates the database
automatically at startup. You see lines like
`Running upgrade 0001 -> 0002` in the logs (`docker compose logs transcryber`).

**Back up the database before you update.** A database update cannot be undone
by going back to an older version of the app.

## Ollama for paragraphs

Paragraph splitting with embeddings (see
[configuration.md](configuration.md#paragraphs-optional)) needs an
[Ollama](https://ollama.com) server. Run it as its own container and set its
URL as `ollama.url`, and set `paragraphs.embedding_model: bge-m3`. Other apps can use the same Ollama server.

- **Memory:** `bge-m3` needs about 1.3 GB while loaded. Ollama unloads it after
  `keep_alive` (default 5 minutes) with no requests. An idle Ollama uses about
  100 MB.
- **Limits:** if other apps load bigger models in the same Ollama, set a memory
  limit on its container and `OLLAMA_MAX_LOADED_MODELS=1`. A model that does
  not fit then only stops Ollama, not the whole server.
- **Network:** Ollama has no login. Do not publish its port to the internet;
  keep it on an internal network that only your apps can reach.
- **Model download:** Transcryber downloads the model into Ollama at startup
  if it is missing, so Ollama needs internet access once and a volume for
  `$HOME/.ollama` (`/root/.ollama` in the official image) so the model is kept.
- **Non-root:** to run Ollama as a non-root user (e.g. `-u 65532:65532`), set
  `HOME` to a path that user owns, for example `-e HOME=/ollama` with the volume
  at `/ollama/.ollama`. Setting `OLLAMA_MODELS` alone is not enough: Ollama also
  writes a key pair to `$HOME/.ollama`. A new named volume on that path is
  owned by root, so `chown -R 65532:65532` it once (the compose file does this
  with an `ollama-init` service).

For local testing, `docker-compose.yml` has an `ollama` service. Start it with
`docker compose --profile ollama up -d` and set
`ollama.url: "http://ollama:11434"`.

The same Ollama server can also run a vision model for image OCR
(`ocr.vision_model`, see [configuration.md](configuration.md#text-from-images-ocr)).
Vision models are much bigger than `bge-m3`: check that the model fits in the
container's memory limit (6 GB in `docker-compose.yml`). With
`OLLAMA_MAX_LOADED_MODELS=1`, Ollama unloads one model to load the other.

## Processing

Transcription runs in a background worker, **one file at a time**. Other uploads
wait in a queue. This keeps a small machine from being overloaded.

The web page shows where a file is: how many files are before it (from all
users, the Telegram bot too), then the percentage transcribed, then splitting
into paragraphs (only with an embedding model). Whisper works through the audio
in parts of up to 30 seconds, so the percentage goes up in steps, and a short
file may show no percentage at all.
