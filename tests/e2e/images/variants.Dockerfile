# Versions of Deep for the tests: good ones, and one for each way in which a version can be broken. See variant.py.
FROM deep:e2e AS base
COPY tests/e2e/images/variant.py /variant.py
ENTRYPOINT ["python", "/variant.py"]

FROM base AS v1
ENV DEEP_VERSION=1.0.0 VARIANT=good

FROM base AS v2
ENV DEEP_VERSION=2.0.0 VARIANT=good

FROM base AS v3
ENV DEEP_VERSION=3.0.0 VARIANT=good

FROM base AS no-start
ENV DEEP_VERSION=2.0.0
ENTRYPOINT ["/missing"]

FROM base AS crash
ENV DEEP_VERSION=2.0.0 VARIANT=crash

FROM base AS hang
ENV DEEP_VERSION=2.0.0 VARIANT=hang

FROM base AS cannot-upgrade
ENV DEEP_VERSION=2.0.0 VARIANT=cannot-upgrade

FROM base AS dies-late
ENV DEEP_VERSION=2.0.0 VARIANT=dies-late

FROM base AS broken-updater
ENV DEEP_VERSION=2.0.0 VARIANT=broken-updater

FROM base AS broken-restore
ENV DEEP_VERSION=2.0.0 VARIANT=broken-restore

FROM base AS broken-finish
ENV DEEP_VERSION=2.0.0 VARIANT=broken-finish
