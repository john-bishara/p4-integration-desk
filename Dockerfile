FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN useradd --create-home desk && mkdir -p /app/data && chown -R desk /app/data
USER desk
ENV DESK_NO_VENV=1 DESK_HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1 OPEN_ACTIONS=0 DEMO_FAULTS=0
EXPOSE 8000
CMD ["python", "start.py"]
