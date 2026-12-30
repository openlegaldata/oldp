ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim

# BuildKit will automatically set TARGETARCH to amd64, arm64, or arm
ARG TARGETARCH

# Replace the SASS_VERSION with the version you want to install
ARG SASS_VERSION=1.64.1

# Install curl and other system dependencies
RUN apt-get update && apt-get install -y \
    git \
    default-libmysqlclient-dev build-essential pkg-config \
    curl ca-certificates \
    xz-utils \
    gettext \
    && apt-get clean


# Install SASS dart (SCSS compiler)
WORKDIR /usr/local

RUN set -eux; \
    \
    # 1) map TARGETARCH → Dart Sass arch
    case "${TARGETARCH}" in \
      amd64) SASS_ARCH=x64   ;; \
      arm64) SASS_ARCH=arm64 ;; \
      arm)   SASS_ARCH=arm   ;; \
      *) echo "Unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    \
    # 2) download & extract directly from GitHub
    FILE=dart-sass-${SASS_VERSION}-linux-${SASS_ARCH}.tar.gz; \
    URL="https://github.com/sass/dart-sass/releases/download/${SASS_VERSION}/${FILE}"; \
    curl -fsSL "$URL" | tar -xz -C /usr/local; 

# 3) ensure it’s executable & in PATH
RUN chmod +x /usr/local/dart-sass/sass; \
    ln -sf /usr/local/dart-sass/sass /usr/local/bin/sass

# sanity check
RUN sass --version

# Install OLDP
RUN mkdir /oldp
WORKDIR /oldp

# settings
ENV DJANGO_SETTINGS_MODULE=oldp.settings
ENV DJANGO_CONFIGURATION=DevConfiguration
ENV DATABASE_URL="sqlite:///dev.db"
ENV DJANGO_SECRET_KEY=foobar12
ENV PYTHONPATH=/oldp/

# Install the exact versions from uv.lock. Keep the uv version pinned as well.
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

# The environment lives outside /oldp so that bind-mounting a checkout over
# /oldp (development) does not hide it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
ENV UV_PYTHON=/usr/local/bin/python
ENV UV_PYTHON_DOWNLOADS=never
ENV UV_LINK_MODE=copy
ENV UV_COMPILE_BYTECODE=1
ENV PATH="/opt/venv/bin:${PATH}"

# Every extra except `docs`: the documentation is built by its own workflow,
# and Sphinx with its dependencies has no use in the application image.
ARG UV_EXTRAS="--extra dev --extra theme-de --extra prod --extra processing --extra mysql --extra search --extra profiling --extra redis"

# Dependencies first, so this layer stays cached until they change
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-cache ${UV_EXTRAS} --no-install-project

# copy remaining project code
COPY . /oldp

# Install oldp itself (editable)
RUN uv sync --locked --no-cache ${UV_EXTRAS}

RUN python manage.py compress --force
RUN python manage.py render_html_pages
RUN python manage.py collectstatic --no-input

# Locale
RUN python manage.py compilemessages --l de --l en

# oldp-de theme is installed from PyPI via pyproject.toml's [theme-de] extra
# (already pulled in by `uv sync` above). Dev can override
# the installed copy by bind-mounting the local repo to /oldp-de and setting
# PYTHONPATH=/oldp-de/src — see docker-compose.de-dev.yaml.

# Commit this image was built from, reported by GET /api/version/. Pass it
# with `--build-arg GIT_SHA=$(git rev-parse HEAD)`. Declared at the end so
# that a new commit id alone does not invalidate the layers above.
ARG GIT_SHA=""
ENV OLDP_GIT_SHA=${GIT_SHA}

# expose the port 8000
EXPOSE 8000

# define the default command to run when starting the container
# gunicorn --bind 0.0.0.0:8000 oldp.wsgi:application
# " --log-file", "-", "--log-level", "debug",
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "oldp.wsgi:application"]

