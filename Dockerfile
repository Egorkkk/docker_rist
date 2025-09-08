# =========================
# 1) СБОРКА librist (builder)
# =========================
FROM debian:bookworm-slim AS builder
ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git \
    build-essential meson ninja-build python3 pkg-config libssl-dev \
 && rm -rf /var/lib/apt/lists/*

# librist (даёт ristsender/ristreceiver)
RUN git clone --depth=1 https://code.videolan.org/rist/librist.git /tmp/librist \
 && meson setup /tmp/librist/build /tmp/librist --buildtype=release \
 && meson compile -C /tmp/librist/build \
 && meson install  -C /tmp/librist/build \
 && (command -v ristsender   || cp /tmp/librist/build/tools/ristsender   /usr/local/bin/) \
 && (command -v ristreceiver || cp /tmp/librist/build/tools/ristreceiver /usr/local/bin/) \
 && ldconfig

# =========================
# 2) ИСТОЧНИК MediaMTX
# =========================
FROM bluenviron/mediamtx:latest AS mediamtx_src
# бинарь: /mediamtx

# =========================
# 3) ФИНАЛЬНЫЙ ОБРАЗ (runtime)
# =========================
FROM debian:bookworm-slim
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl ffmpeg bash coreutils tini \
    iproute2 iptables iputils-ping libssl3 python3 python3-venv python3-pip \
 && rm -rf /var/lib/apt/lists/*

# librist CLI
COPY --from=builder /usr/local/lib/ /usr/local/lib/
COPY --from=builder /usr/local/bin/ristsender   /usr/local/bin/ristsender
COPY --from=builder /usr/local/bin/ristreceiver /usr/local/bin/ristreceiver
RUN ldconfig

# MediaMTX + его конфиг
COPY --from=mediamtx_src /mediamtx /opt/mediamtx/mediamtx
COPY mediamtx.yml /etc/mediamtx.yml

# Мини-панель (менеджер процессов + HTML)
# Если у тебя есть директория app/ с ассетами — копируем её (не обязательно)
COPY app /opt/app

# >>> создаём venv и ставим зависимости для API-менеджера
RUN python3 -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir fastapi "uvicorn[standard]" pyyaml

# >>> создаём пользователей для owner-маркировки (фиксированные UID/GID)
# Если тебе нужны другие UID — поменяй 4011..4014 на свои.
RUN set -eux; \
    addgroup --system --gid 4011 rist1; adduser --system --uid 4011 --gid 4011 --disabled-login --shell /usr/sbin/nologin rist1; \
    addgroup --system --gid 4012 rist2; adduser --system --uid 4012 --gid 4012 --disabled-login --shell /usr/sbin/nologin rist2; \
    addgroup --system --gid 4013 rist3; adduser --system --uid 4013 --gid 4013 --disabled-login --shell /usr/sbin/nologin rist3; \
    addgroup --system --gid 4014 rist4; adduser --system --uid 4014 --gid 4014 --disabled-login --shell /usr/sbin/nologin rist4

# >>> кладём менеджер с мультипроцессным ristsender (paths)
# Помести рядом с Dockerfile файл manager_paths.py — он попадёт в /opt/app/
COPY app/manager_paths.py /opt/app/manager_paths.py

# Логи по умолчанию сюда (совпадает с volume из compose)
RUN mkdir -p /var/log/rist

EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini","--","/opt/venv/bin/uvicorn","manager_paths:app","--app-dir","/opt/app","--host","0.0.0.0","--port","8080"]
