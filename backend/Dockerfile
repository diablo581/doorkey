FROM python:3.12-slim AS packages

WORKDIR /app

COPY requirements.txt .
# Only packages published before this date, see requirements.txt.
ARG PACKAGES_AS_OF
RUN pip install --no-cache-dir "pip>=26.1" \
    && pip install --no-cache-dir --uploaded-prior-to "${PACKAGES_AS_OF}T00:00:00Z" -r requirements.txt

# The final image needs a file from this stage, so a failing test fails the build.
FROM packages AS test
COPY app ./app
COPY tests ./tests
RUN pip install --no-cache-dir pytest && python -m pytest -q -p no:cacheprovider && touch /tests-passed

FROM packages
COPY --from=test /tests-passed /tests-passed
COPY app ./app

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
