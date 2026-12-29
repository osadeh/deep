# The unit suite, on the Python that Deep ships with.
FROM deep:e2e
COPY requirements/dev.txt requirements/
RUN pip install -q --root-user-action ignore --require-hashes --only-binary :all: -r requirements/dev.txt
COPY pyproject.toml ./
COPY tests/ tests/
ENTRYPOINT ["python", "-m", "pytest", "-p", "no:cacheprovider", "tests/unit"]
