# Docker & Podman

OLDP has a containerized version based on Docker or Podman. 
If you just want to try out the platform locally, this is the recommended way to do it.
The Docker image is available at [Github package registry](https://github.com/openlegaldata/oldp/pkgs/container/oldp).


## Getting started

The OLDP web app depends services like search, db, cache.
To run all service in orchestrated fashion use `docker compose` or `podman compose`, or use the commands from the `Makefile` as following:

```bash
# Build & start services (calls podman/docker compose up)
make up

# Web server will start at: http://localhost:8000
```

To stop the services run `make down` or press `CRTL+C`.

In beginning the database will be empty, thus, we need to create all tables in the newly created database.
```bash
make migrate
```

You have probably noticed that you set the login credentials for the MySQL database in `docker-compose.yaml`.
By default, Django is using the same settings.
But if you change those, you need to adjust the `DATABASE_URL` variable.

```bash
export DATABASE_URL="mysql://oldp:oldp@127.0.0.1/oldp"
```

Import some dummy data (from fixtures - see more in testing docs)
```bash
make load-dummy-data
```

Rebuild search index:
```bash
make rebuild-index
```


Compile localization files
```bash
make compile-locale


```

Create superuser (admin, pw: admin)
```
docker exec -it oldp_app_1 python manage.py shell -c \
    "from django.contrib.auth.models import User; User.objects.create_superuser('admin', 'admin@example.com', 'admin')"
```



## Published images

Images are published to `ghcr.io/openlegaldata/oldp` by GitHub Actions:

| Workflow | When | Tags |
|----------|------|------|
| Publish (`publish.yaml`) | a release, started by hand | `v<version>`, the full commit id, `latest` |
| Publish build (`publish-image.yaml`) | every push to `main`; by hand for any branch, tag or commit | the full commit id |

Both call `build-image.yaml`. It builds a commit once: when an image for the
commit is already in the registry, further tags are put on that image instead
of building a second one.

Every image records the commit it was built from (`OLDP_GIT_SHA`), which
`GET /api/version/` reports.

### Pin deployments by digest

A tag can be moved to another image, and two builds of one commit are not the
same image (the base image and the system packages are resolved at build
time). Only the digest names one image, so a deployment should pin it:

```yaml
services:
  app:
    image: ghcr.io/openlegaldata/oldp@${OLDP_IMAGE_DIGEST}
    environment:
      OLDP_IMAGE_DIGEST: ${OLDP_IMAGE_DIGEST}
```

Passing the same value into the container lets `GET /api/version/` report the
digest. Each workflow run prints the digest in its summary. To look it up
later:

```bash
docker buildx imagetools inspect ghcr.io/openlegaldata/oldp:v0.19.1 \
    --format '{{json .Manifest}}' | jq -r .digest
```

To deploy a fix before the next release, run "Publish build" for the commit
and pin the digest it prints, instead of building an image on the server.
`latest` is meant for trying the platform locally, not for deployments.

To record the commit in an image you build yourself (`make build-image` does
this):

```bash
docker build --build-arg GIT_SHA=$(git rev-parse HEAD) -t oldp .
```

## Common issues

### Old image version

If you encounter any problems, please pull the latest image first.

```bash
docker pull ghcr.io/openlegaldata/oldp:latest
```

### Invalid file system permissions
Sometimes Elasticsearch has problems writing to its data directory. To solve this, set access rights:

```
# Quick & Dirty
chmod 777 docker/data/es

# Correct user group
chown docker:docker docker/data/es
```


## Additional notes

```
# Build image from repo
docker build -t oldp .

# Tag image as latest
# - locally
docker tag oldp:latest  

# - GitHub Container Registry (ghcr.io)
docker tag oldp ghcr.io/openlegaldata/oldp:latest  

# Push to registry
docker push ghcr.io/openlegaldata/oldp:latest

# Start a container
docker run oldp

# Override environment variables
docker run -e DATABASE_URL="sqlite:///db/db.sqlite" -it oldp python manage.py runserver



```

The image installs the exact versions pinned in `uv.lock` into `/opt/venv`. The build
fails if `uv.lock` is out of date with `pyproject.toml`; run `make lock` to update it.
To add a package to a running container, use `uv pip install --python /opt/venv <package>`
(plain `pip` installs outside that environment).
