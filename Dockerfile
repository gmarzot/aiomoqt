ARG PYTHON_IMAGE=python:3.12-slim

# MPEG-TS media scenarios (target interop-ts): ffmpeg and TSDuck, which the
# runner's fixture generator and check-ts.py need.
FROM ${PYTHON_IMAGE} AS ts-tools
ARG TSDUCK_VERSION=3.45-4798
ARG TSDUCK_SHA256_AMD64=b9960bb4347384342e583f3df7301c1c23489956ad0acf3e8f05703ff36c2259
ARG TSDUCK_SHA256_ARM64=f529beac3a5b7962d3d1c9be083e013212de03e4eba55d6d5288c64126f166fc
# tsp's new-version notice would count as a continuity report in check-ts.py.
ENV TSDUCK_NO_VERSION_CHECK=1
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl ffmpeg; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) sum="$TSDUCK_SHA256_AMD64" ;; \
        arm64) sum="$TSDUCK_SHA256_ARM64" ;; \
        *) echo "no TSDuck package for $arch" >&2; exit 1 ;; \
    esac; \
    deb="/tmp/tsduck_${TSDUCK_VERSION}.debian13_${arch}.deb"; \
    curl -fsSL --retry 5 -o "$deb" "https://github.com/tsduck/tsduck/releases/download/v${TSDUCK_VERSION}/tsduck_${TSDUCK_VERSION}.debian13_${arch}.deb"; \
    echo "$sum  $deb" | sha256sum -c -; \
    apt-get install -y --no-install-recommends "$deb"; \
    rm -f "$deb"; \
    rm -rf /var/lib/apt/lists/*; \
    tsp --version

# The runner's check-ts.py and fixtures, from a pinned runner commit; the
# generator checks each fixture, and the oracle's sensitivity test runs.
FROM ts-tools AS ts-fixtures
ARG RUNNER_REPO=englishm/moq-interop-runner
ARG RUNNER_COMMIT=bd177946b96b4c1112b1295fbff9f8cd1f8dce2c
RUN set -eu; \
    base="https://raw.githubusercontent.com/${RUNNER_REPO}/${RUNNER_COMMIT}/lib/media/mpeg-ts"; \
    mkdir -p /runner/test /fixture; cd /runner; \
    for f in make-fixture.sh check-ts.py splice-step.py test/test-check-ts.sh; do \
        curl -fsSL --retry 5 -o "$f" "$base/$f"; \
    done; \
    bash make-fixture.sh /fixture/fixture.ts; \
    bash make-fixture.sh --step /fixture/fixture-step.ts; \
    bash make-fixture.sh --mpts /fixture/fixture-mpts.ts; \
    bash test/test-check-ts.sh

FROM ts-tools AS interop-ts
WORKDIR /app
ARG VERSION=0.0.0
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}
COPY . .
RUN pip install --no-cache-dir .
COPY --from=ts-fixtures /fixture /app/fixture
COPY --from=ts-fixtures /runner/check-ts.py /app/check-ts.py
ENV MEDIA_FIXTURE_DIR=/app/fixture MEDIA_TS_CHECKER=/app/check-ts.py MEDIA_SUITE=ts
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# The default target: no media tools.
FROM ${PYTHON_IMAGE}

WORKDIR /app

# setuptools_scm needs a version when .git isn't present in the build
# context (which .dockerignore deliberately excludes to keep the image
# small). The release workflow passes the tag as --build-arg VERSION=x.y.z.
ARG VERSION=0.0.0
ENV SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

COPY . .

RUN pip install --no-cache-dir .

# Role switch for the moq-interop-runner. The runner expects two
# container shapes from a single image: a client (default) and a
# relay (selected via MOQT_ROLE=relay). The relay binds UDP/4443 by
# default and loads /certs/cert.pem + /certs/priv.key per the runner's
# certs convention.
#
# MOQT_ROLE=relay starts aiomoqt-relay: no authentication or rate limiting.
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
