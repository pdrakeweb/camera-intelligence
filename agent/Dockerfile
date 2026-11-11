# Used both for the Home Assistant add-on (the Supervisor passes BUILD_FROM
# from build.yaml) and as a standalone image (docker build agent/).
ARG BUILD_FROM=python:3.12-slim
FROM ${BUILD_FROM}

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY pyproject.toml DOCS.md ./
COPY src ./src
RUN pip install . && rm -rf /root/.cache

VOLUME ["/data"]
ENTRYPOINT ["camera-intel-agent"]
CMD ["run"]
