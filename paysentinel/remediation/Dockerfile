FROM python:3.12-slim
WORKDIR /app
RUN groupadd --gid 1000 app && useradd --uid 1000 --gid app --no-create-home app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY rollback_handler.py .
USER 1000
EXPOSE 8081
CMD ["python", "rollback_handler.py", "serve"]
