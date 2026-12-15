FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8765 AMH_DATA=/var/lib/amh HOME=/home/amh
RUN useradd -m -u 10001 amh && install -d -m 700 -o amh -g amh /var/lib/amh
WORKDIR /opt/amh
COPY *.py LICENSE ./
COPY docs/memory-policy.md docs/
COPY examples/sessions/ examples/sessions/
COPY web/index.html web/workflow.js web/workflow.css web/
COPY skills/agent-memory/ skills/agent-memory/
USER amh
EXPOSE 8765
CMD ["python", "app.py"]
