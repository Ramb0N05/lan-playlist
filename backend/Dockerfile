# Backend + built frontend in one image (NFR-001; frontend served by the backend container).
FROM node:22-bookworm AS frontend-build
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
# --root-user-action=ignore: safe inside the container, suppresses the root-user pip warning
RUN pip install --no-cache-dir --root-user-action=ignore \
    "fastapi>=0.167" \
    "uvicorn[standard]>=0.56" \
    "sqlalchemy>=2.1" \
    "httpx>=0.29" \
    "apscheduler>=3.11" \
    "argon2-cffi>=25.1" \
    "pydantic>=2.14" \
    "pydantic-settings>=2.16" \
    "skyfield>=1.55" \
    "cryptography>=43" \
    "python-multipart>=0.0.20"
COPY backend/app ./app
COPY backend/VERSION ./VERSION
# PLG-ANF-013: builtin plugins (feature detectors) ship read-only inside the image
COPY plugins/builtin /app/plugins-builtin
COPY --from=frontend-build /frontend/dist ./frontend/dist
RUN mkdir -p /app/data
ENV DATABASE_URL="sqlite:////app/data/app.db" \
    FRONTEND_DIST="/app/frontend/dist"
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
