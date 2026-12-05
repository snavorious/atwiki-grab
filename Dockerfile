# ArchiveTeam/grab-base builds a wget-lua + Python 3.9 base and declares
# `ONBUILD COPY . /grab` + `ONBUILD RUN ... sh warrior-install.sh`, so a
# project's own Dockerfile is normally just this one line; warrior-install.sh
# (next to this file) does the project-specific setup. pipeline.py lives at
# the repo root, matching grab-base-df's own entrypoint.sh default
# (`run-pipeline3 --disable-web-server pipeline.py`) -- no override needed.
#
# NOTE: pin this to a specific tag or digest before a real submission --
# `latest` drifts, and this project has never been built against it.
FROM atdr.meo.ws/archiveteam/grab-base:nss

LABEL version="20261202.01"
