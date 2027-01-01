# Lumen, as a container: his dependencies at the versions his tests run (constraints.txt), then
# the source. One exact Python release, pinned by digest: the release .python-version gives the
# tests. A rebuilt image under the same tag changes nothing until a commit moves these lines.
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml constraints.txt ./
RUN uv pip install --system --no-cache -r pyproject.toml -c constraints.txt

COPY . .

CMD ["python", "bot.py"]
