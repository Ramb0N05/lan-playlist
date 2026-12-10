# Backend + built frontend in one image (NFR-001; frontend served by the backend container).
FROM node:22-bookworm AS frontend-build
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir \
    fastapi "uvicorn[standard]" sqlalchemy httpx apscheduler argon2-cffi pydantic pydantic-settings astral
COPY backend/app ./app
COPY --from=frontend-build /frontend/dist ./frontend/dist
RUN mkdir -p /app/data
ENV DATABASE_URL="sqlite:////app/data/app.db"
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
