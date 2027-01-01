FROM python:3.12-slim AS packages

WORKDIR /app
COPY requirements.txt .
# Only packages published before this date, see requirements.txt.
ARG PACKAGES_AS_OF
RUN pip install --no-cache-dir "pip>=26.1" \
    && pip install --no-cache-dir --uploaded-prior-to "${PACKAGES_AS_OF}T00:00:00Z" -r requirements.txt

# The final image needs a file from this stage, so a failing test fails the build.
FROM packages AS test
COPY pki_service.py ./pki_service.py
COPY tests ./tests
RUN pip install --no-cache-dir pytest && python -m pytest -q -p no:cacheprovider && touch /tests-passed

FROM packages
COPY --from=test /tests-passed /tests-passed
COPY pki_service.py .

ENV PYTHONUNBUFFERED=1
# Long-running: creates the CA on a fresh install, keeps the server
# certificate covering the right names, and renews it long before it can
# expire. See pki_service.py's docstring for the design rules.
CMD ["python", "/app/pki_service.py", "run"]
