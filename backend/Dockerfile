# 誉天开放平台 — 后端与预置前端一体化生产 Dockerfile
FROM python:3.12-slim

WORKDIR /app

# 配置国内源加速依赖安装并精简镜像层体积
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r /app/backend/requirements.txt

# 拷贝后端代码与已预编译好的前端静态产物（选项 A：无需在镜像内安装 Node.js）
COPY backend /app/backend
COPY frontend/dist /app/frontend/dist

WORKDIR /app/backend
ENV PYTHONUNBUFFERED=1
ENV FRONTEND_DIST_DIR=/app/frontend/dist

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
