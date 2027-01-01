FROM python:3.12-slim AS packages

# git+ca-certificates: PlatformIO fetches the esp32 platform/toolchain
# and libraries over git/https.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Only packages published before this date, see requirements.txt.
ARG PACKAGES_AS_OF
RUN pip install --no-cache-dir "pip>=26.1" \
    && pip install --no-cache-dir --uploaded-prior-to "${PACKAGES_AS_OF}T00:00:00Z" -r requirements.txt

# Pre-install the esp32 platform + toolchain at image-build time (a few
# hundred MB) so a real build later doesn't pay that cost, and doesn't
# need network access beyond fetching the small Arduino libraries. Same
# pinned pioarduino release as firmware/platformio.ini (Arduino core 3.x /
# ESP-IDF 5.x - see that file's comment for why it's not the official
# `espressif32` platform name) - keep these two in sync by hand; nothing
# enforces it automatically.
#
# Unlike the official `espressif32` platform, `pio pkg install --global
# --platform <url>` against this fork only installs its package-manager
# stub - it does NOT fetch the actual toolchain/framework (confirmed by
# inspecting the resulting image: only a `tool-esp_install` stub package
# was present, not `toolchain-xtensa-esp-elf`). Those are instead fetched
# lazily on the first real `pio run` against a project that names this
# platform. So a throwaway dummy project is built here instead, purely to
# force that fetch onto this layer - it's deleted afterward, but the
# global `~/.platformio/packages` cache it populates is not.
RUN pio pkg install --global --platform https://github.com/pioarduino/platform-espressif32/releases/download/55.03.312-1/platform-espressif32.zip \
    && mkdir -p /tmp/warm/src \
    && printf '[env:esp32dev]\nplatform = https://github.com/pioarduino/platform-espressif32/releases/download/55.03.312-1/platform-espressif32.zip\nboard = esp32dev\nframework = arduino\n' > /tmp/warm/platformio.ini \
    && printf 'void setup() {}\nvoid loop() {}\n' > /tmp/warm/src/main.cpp \
    && pio run -d /tmp/warm \
    && rm -rf /tmp/warm

# The final image needs a file from this stage, so a failing test fails the build.
FROM packages AS test
COPY app ./app
COPY tests ./tests
RUN pip install --no-cache-dir pytest && python -m pytest -q -p no:cacheprovider && touch /tests-passed

FROM packages
COPY --from=test /tests-passed /tests-passed
COPY app ./app
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001"]
