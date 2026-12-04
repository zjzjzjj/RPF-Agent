# RPF-Agent 服务镜像（构建上下文 = 仓库根：docker build -f deploy/Dockerfile -t rpf-agent:latest .）
# 数据不进镜像：运行时 -v <宿主机>/data:/app/data 挂载；.env 由 --env-file 注入。
FROM python:3.11-slim

WORKDIR /app/backend

# 依赖单独一层：代码变更时命中缓存，不必重装
COPY deploy/requirements-frozen.txt .
RUN pip install --no-cache-dir -r requirements-frozen.txt \
    -i https://pypi.tuna.tsinghua.edu.cn/simple

# OpenCV / RapidOCR need these shared libraries in the slim runtime image.
# 2026-11-23：apt 换清华镜像——deb.debian.org 直连实测 18s/包（构建缓存被挤掉后
# 重建卡 15 分钟+），与 pip 层同源走镜像。
# 2026-12-04：+unar——RAR 项目包解压后端（rarfile 头解析纯 Python，解压需外部工具；
# Debian 的 unrar 在 non-free 不可用，unar（The Unarchiver）在 main 且支持 RAR4/5）。
RUN sed -i 's|http://deb.debian.org|https://mirrors.tuna.tsinghua.edu.cn|g; s|https://deb.debian.org|https://mirrors.tuna.tsinghua.edu.cn|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=2 -o Acquire::https::Timeout=30 update \
    && apt-get -o Acquire::Retries=2 -o Acquire::https::Timeout=30 install -y --no-install-recommends libgl1 libglib2.0-0 libxcb1 unar \
    && rm -rf /var/lib/apt/lists/*

COPY backend /app/backend
COPY frontend/dist /app/frontend/dist

ENV PYTHONUNBUFFERED=1 \
    BID_EVAL_STATIC_DIR=/app/frontend/dist

EXPOSE 18200
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18200", "--workers", "1"]
