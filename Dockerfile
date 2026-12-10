# Base image: Wolfi (Chainguard). glibc-based, so the Python ML wheels used here
# (ctranslate2, PyAV, onnxruntime, cryptography) install exactly as on Debian,
# while the base has a much smaller package/CVE surface than debian:slim.
# Runs as the built-in nonroot user; see docker-compose.yml for the volume setup.
#
# Pinned by digest for reproducibility (Chainguard's free tier publishes only
# :latest / :latest-dev, so there is no version tag to pin). Refresh with:
#   docker buildx imagetools inspect cgr.dev/chainguard/wolfi-base:latest
# then update the sha256 below (and `docker pull` it so the new digest is local).
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:cc7d4006ee760d035bbfb8475cabbed324d2ee400bfce8972742a318608d31fd

# python-3.12 / py3.12-pip: the interpreter + pip.
# libstdc++, libgomp: REQUIRED at runtime by ctranslate2 / onnxruntime (OpenMP).
# No ffmpeg package: faster-whisper decodes via PyAV, whose wheel bundles its own
# ffmpeg libraries (av.libs). The ffmpeg CLI is never called, so installing it
# would only add ~30 MB and extra CVE surface. (If an exotic container format
# ever fails, add `ffmpeg` back here.)
# tesseract: OCR for images (app/ocr.py). Its language data comes below.
RUN apk add --no-cache \
      python-3.12 \
      py3.12-pip \
      libstdc++ \
      libgomp \
      tesseract

# Tesseract language data (eng, nld, spa, rus, kat) from tesseract-ocr/tessdata_fast,
# tag 4.1.0 (Apache-2.0). Wolfi has no packages for nld, rus or kat, so all five
# come from the same upstream release, checked by SHA-256. "fast" models are
# smaller and quicker on a CPU than tessdata_best, with a little less accuracy.
# Docker downloads each file and stops the build if the checksum is wrong.
# --chmod: files from a URL are otherwise readable by root only.
# To add a language: add an ADD line here and its code to ocr.languages in config.yaml.
ARG TESSDATA_URL=https://github.com/tesseract-ocr/tessdata_fast/raw/4.1.0
ADD --chmod=644 --checksum=sha256:7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2 \
    ${TESSDATA_URL}/eng.traineddata /usr/share/tessdata/
ADD --chmod=644 --checksum=sha256:ced0e5e046a84c908a6aa7accbef9a232c4a5d9a8276691b81c6ee64d02963f6 \
    ${TESSDATA_URL}/nld.traineddata /usr/share/tessdata/
ADD --chmod=644 --checksum=sha256:6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464 \
    ${TESSDATA_URL}/spa.traineddata /usr/share/tessdata/
ADD --chmod=644 --checksum=sha256:e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225 \
    ${TESSDATA_URL}/rus.traineddata /usr/share/tessdata/
ADD --chmod=644 --checksum=sha256:557abb6f1c68bc1b286f1bdd00bb6b82f85a427a91899807dab6c2f6c7986731 \
    ${TESSDATA_URL}/kat.traineddata /usr/share/tessdata/

WORKDIR /app

# Infra paths only — all app config (whisper, db, secret, token, users) lives in
# config.yaml, mounted at runtime. HF_HOME is where the model cache is stored.
ENV HF_HOME=/models \
    DATA_DIR=/app/data

COPY requirements.txt .
# --break-system-packages: this is a single-purpose container, so installing
# into the system interpreter (PEP 668 "externally managed") is fine here.
#
# After installing deps, remove pip: it is only needed at build time, and the
# py3.12-pip package vendors a copy of pkg_resources that declares an old,
# CVE-flagged setuptools (CVE-2025-47273) in pip/_vendor/bom.cdx.json. We first
# `apk add py3.12-setuptools` to mark setuptools as explicitly-wanted so that
# removing pip does not cascade-delete it (pip depends on it); the real
# setuptools (84.2.1) stays for any runtime pkg_resources use.
RUN pip install --no-cache-dir --break-system-packages -r requirements.txt \
 && apk add --no-cache py3.12-setuptools \
 && apk del py3.12-pip

COPY app ./app

# Writable dirs owned by the built-in nonroot user (uid/gid 65532). When mounted
# as NAMED volumes, Docker initializes them with this ownership, so the app can
# write with no host-side chown and no root at runtime. See docker-compose.yml.
RUN mkdir -p /app/data /models && chown -R nonroot:nonroot /app/data /models

USER nonroot

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
