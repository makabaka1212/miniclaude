FROM python:3.12-slim
RUN python -m pip install --no-cache-dir --disable-pip-version-check "pytest>=8,<10"
COPY runner.py /opt/runner.py
USER 10001:10001
WORKDIR /work
ENTRYPOINT ["python", "-I", "-B", "/opt/runner.py"]
