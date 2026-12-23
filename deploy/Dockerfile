FROM rust:1.100.1-bookworm@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d AS compiler
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
COPY config.yaml ./
COPY workflows ./workflows
COPY web/dist ./web/dist
COPY crates/contextplay-plan ./crates/contextplay-plan
RUN cargo build --release --locked --bin contextplay

FROM ghcr.io/astral-sh/uv:0.10.8@sha256:88234bc9e09c2b2f6d176a3daf411419eb0370d450a08129257410de9cfafd2a AS uv
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS python
FROM postgres:17-bookworm@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7 AS postgres

FROM python AS python-dependencies
WORKDIR /opt/contextplay
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
ENV UV_PYTHON_DOWNLOADS=never
RUN uv sync --locked --no-dev --extra worker --no-install-project --python /usr/local/bin/python3.12
RUN install -D -m 0644 /usr/lib/*-linux-gnu/libsqlite3.so.0 /backup-libs/libsqlite3.so.0

FROM postgres AS database
RUN install -d -o postgres -g postgres -m 0755 /run/cp-pg \
    && touch /run/cp-pg/.volume
COPY --chmod=0555 deploy/init-db.sh /docker-entrypoint-initdb.d/10-contextplay.sh
USER postgres

FROM postgres AS backup
COPY --from=python /usr/local /usr/local
COPY --from=python-dependencies /backup-libs/libsqlite3.so.0 /usr/local/lib/
COPY --from=python-dependencies /opt/contextplay/.venv /opt/contextplay/.venv
RUN ldconfig && install -d -o 10001 -g 10001 -m 0700 /var/lib/contextplay \
    && touch /var/lib/contextplay/.volume
COPY scripts/team-backup.py scripts/team_recovery.py scripts/team_continuity.py scripts/team_keys.py /opt/contextplay/
COPY --chmod=0555 deploy/backup.sh /usr/local/bin/contextplay-backup
ENV PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
RUN pg_dump --version && pg_restore --version && psql --version \
    && /usr/local/bin/contextplay-backup --help
ENTRYPOINT ["/usr/local/bin/contextplay-backup"]

FROM python AS application
COPY --from=compiler /build/target/release/contextplay /usr/local/bin/contextplay
WORKDIR /opt/contextplay
COPY --from=python-dependencies /opt/contextplay/.venv /opt/contextplay/.venv
RUN install -d -o 10001 -g 10001 -m 0700 /var/lib/contextplay \
    && touch /var/lib/contextplay/.volume
COPY config.yaml ./
COPY sdk/python/contextplay ./sdk/python/contextplay
COPY web/dist ./web/dist
COPY workflows ./workflows
COPY scripts/attest-worker.py ./attest-worker.py
COPY deploy/check-build.py deploy/check-health.py deploy/build-key.py deploy/configure.py ./
ENV PYTHONDONTWRITEBYTECODE=1
COPY --chmod=0555 deploy/start.sh /usr/local/bin/contextplay-start
RUN .venv/bin/python configure.py config.yaml config.yaml
USER 10001:10001
RUN contextplay --help \
    && .venv/bin/python -c 'from pathlib import Path; import runpy; runpy.run_path("attest-worker.py")["build"](Path("config.yaml"), 1)' \
    && test -s web/dist/index.html && test -s web/dist/slides.html
ENTRYPOINT ["/usr/local/bin/contextplay-start"]

FROM nginxinc/nginx-unprivileged:1.28-alpine@sha256:7377697a821c131a924a7105fafbe7414db4e9fcc77a6f08f776f33f141ec3f8 AS gateway
COPY deploy/nginx.conf /etc/nginx/nginx.conf
ENTRYPOINT ["nginx"]
CMD ["-g", "daemon off;"]
