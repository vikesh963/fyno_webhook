# Test image for CI (pytest + app). Not deployed.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY app app
COPY sql sql
COPY tests tests
COPY pytest.ini ./
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
