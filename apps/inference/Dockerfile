# Build from this folder with SSH forwarding, so uv can fetch the pinned patternlab packages:
#   docker build --ssh default -t aml-inference:latest apps/inference
FROM python:3.12-slim-bookworm

ARG LLAMA_CPP_REF=master

RUN apt-get update && apt-get install -y --no-install-recommends \
        git openssh-client cmake g++ make curl libcurl4-openssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 --branch "${LLAMA_CPP_REF}" \
        https://github.com/ggml-org/llama.cpp.git /opt/llama.cpp \
    && cmake -S /opt/llama.cpp -B /opt/llama.cpp/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build /opt/llama.cpp/build --config Release -j"$(nproc)" \
    && if [ -x /opt/llama.cpp/build/bin/llama ]; then \
         cp /opt/llama.cpp/build/bin/llama /usr/local/bin/llama; \
       else \
         cp /opt/llama.cpp/build/bin/llama-server /usr/local/bin/llama; \
       fi \
    && rm -rf /opt/llama.cpp/build

COPY --from=ghcr.io/astral-sh/uv:0.12.2 /uv /usr/local/bin/uv

WORKDIR /app

# The packages are pinned to git tags of the monorepo. The SSH host alias in the
# pins (github.com-raptorx) maps to github.com with the forwarded agent's key.
COPY pyproject.toml uv.lock ./
RUN --mount=type=ssh \
    mkdir -p /root/.ssh \
    && ssh-keyscan github.com >> /root/.ssh/known_hosts \
    && printf 'Host github.com-raptorx\n  HostName github.com\n  User git\n' > /root/.ssh/config \
    && UV_COMPILE_BYTECODE=1 uv sync --frozen --no-dev --no-install-project
ENV PATH=/app/.venv/bin:$PATH

COPY intent/GraphToken/graph_tokenize.py /app/intent/GraphToken/graph_tokenize.py
COPY intent/inference /app/intent/inference
COPY mule/GraphToken/predict.py /app/mule/GraphToken/predict.py
COPY mule/score.py /app/mule/score.py
COPY sequence /app/sequence
COPY motif /app/motif
COPY taxonomy /app/taxonomy
COPY ato/ETL /app/ato/ETL
COPY ato/inference /app/ato/inference
COPY cron /app/cron

RUN chmod +x /app/cron/run.sh /app/ato/inference/run.sh /app/intent/inference/run.sh /app/intent/inference/serve.sh

ENV LLAMA_BIN=/usr/local/bin/llama
ENV INFERENCE_SCHEMA=/app/cron/schema.sql
ENV CUDA_VISIBLE_DEVICES=

WORKDIR /app
ENTRYPOINT ["/app/cron/run.sh"]
