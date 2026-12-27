FROM node:22-slim AS ui
WORKDIR /web
COPY web/package*.json ./
RUN npm ci --ignore-scripts --no-fund --no-audit
COPY web/ ./
RUN npm run build

FROM nginx:alpine AS frontend
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=ui /web/dist/ /usr/share/nginx/html/
EXPOSE 8080

FROM python:3.12-slim AS runtime
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1
WORKDIR /app
COPY pyproject.toml LICENSE ./
RUN python -c 'import tomllib; p=tomllib.load(open("pyproject.toml","rb"))["project"]; print(*p["dependencies"],*p["optional-dependencies"]["web"],sep="\n")' > /tmp/runtime.txt \
    && python -m pip install --no-cache-dir --disable-pip-version-check -r /tmp/runtime.txt \
    && mkdir -p /data /run/mini \
    && chown 10001:10001 /data /run/mini
COPY src/mini_claude/ ./mini_claude/
USER 10001:10001
ENTRYPOINT ["python", "-m", "mini_claude.web.container"]
