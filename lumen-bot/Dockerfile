# Lumen, as a container: his dependencies at the versions his tests run (constraints.txt), then
# the source. One exact Python release, pinned by digest: the release .python-version gives the
# tests. A rebuilt image under the same tag changes nothing until a commit moves these lines.
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
COPY --from=ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 /uv /usr/local/bin/uv

WORKDIR /app

COPY pyproject.toml constraints.txt ./
RUN uv pip install --system --no-cache -r pyproject.toml -c constraints.txt

COPY . .

CMD ["python", "bot.py"]
