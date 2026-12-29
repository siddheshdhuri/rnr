FROM node:22-slim AS webapp

WORKDIR /webapp

COPY webapp/package.json webapp/package-lock.json ./
RUN npm ci
COPY webapp ./
RUN npm run build

FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY migrations ./migrations
COPY certs ./certs
COPY alembic.ini .
COPY --from=webapp /webapp/dist ./webapp/dist

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
