# ERPNext with a custom app baked in, the way people build their own image. APP=no leaves the app out: an image somebody built wrongly.
ARG BASE
FROM ${BASE}
ARG APP=yes
ARG PATCHES
COPY --chown=frappe:frappe invented /tmp/invented
RUN if [ "$APP" = yes ]; then mv /tmp/invented apps/invented && for d in env/lib/python*/site-packages; do echo "$PWD/apps/invented" > "$d/invented.pth"; done; echo "$PATCHES" >> apps/invented/invented/patches.txt; fi
