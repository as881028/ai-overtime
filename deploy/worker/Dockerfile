FROM python:3.12-slim
COPY fixtures/*.py /opt/ai-overtime/fixtures/
COPY overtime/runner.py /opt/ai-overtime/overtime/
USER 65534:65534
WORKDIR /tmp
ENTRYPOINT ["python3", "-I", "-B", "/opt/ai-overtime/overtime/runner.py"]
