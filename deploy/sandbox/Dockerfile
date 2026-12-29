FROM node:22-slim AS node
FROM python:3.12-slim
RUN python -m pip install --no-cache-dir --disable-pip-version-check "pytest>=8,<10"
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && mkdir /opt/node_modules \
    && ln -s /usr/local/lib/node_modules/npm/node_modules/semver /opt/node_modules/semver \
    && node --version && npm --version
COPY runner.py install.py /opt/
USER 10001:10001
WORKDIR /work
ENTRYPOINT ["python", "-I", "-B", "/opt/runner.py"]
