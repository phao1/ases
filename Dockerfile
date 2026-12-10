FROM python:3.12-bookworm AS build
WORKDIR /build
RUN --mount=type=secret,id=pip_ca,target=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt python -m pip install --no-cache-dir pyinstaller==6.16.0 "setuptools>=68"
COPY pyproject.toml ./
COPY src/ases/ src/ases/
RUN python -m pip install --no-cache-dir --no-build-isolation --no-deps . \
 && PYTHONHASHSEED=0 python -m PyInstaller --onefile --name ases-agent /usr/local/bin/ases-agent

FROM scratch AS binary
COPY --from=build /build/dist/ases-agent /ases-agent

FROM debian:bookworm-slim AS runtime
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
COPY --from=binary /ases-agent /usr/local/bin/ases-agent
WORKDIR /workspace
ENTRYPOINT ["/usr/local/bin/ases-agent"]
CMD ["--help"]
