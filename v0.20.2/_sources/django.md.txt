# Django - Notes & Useful commands

Here you can find useful Django commands:

## Django basics

```
python manage.py runserver --insecure
python manage.py shell
python manage.py makemigrations laws
python manage.py migrate
python manage.py createsuperuser
./manage.py changepassword admin  #to set the password for the Django admin user

python manage.py startapp appname
python manage.py test appname


```

## Custom commands
```
python manage.py process_laws --empty --limit 100 --min-lines 1000
python manage.py process_cases --limit 10
python manage.py import_courts --input oldp/apps/courts/data/ecli.csv --empty

```

In dev & before deployment
```

python manage.py collectstatic --noinput
python manage.py collectstatic --noinput --ignore=*.scss

./manage.py compilescss

python manage.py makemessages --locale=en --locale=de --ignore=env --ignore=workingdir
python manage.py compilemessages --l de --l en

# API token
./manage.py drf_create_token <username>

```

Migrations

```
./manage.py showmigrations

# Reset
./manage.py migrate appname zero --fake


# Login and drop tables
./manage.py dbshell

drop table cases_case;
drop table cases_relatedcase;

drop table references_casereference;
drop table references_casereferencemarker;
drop table references_lawreference;
drop table references_lawreferencemarker;


```

## Search

```
./manage.py rebuild_index
./manage.py update_index
```


## Tests

```
# All tests
./manage.py test

# Specific app tests
./manage.py test oldp.apps.cases --keepdb
```


## Cache

Page views decorated with `cache_per_role` (`oldp/utils/cache_per_user.py`) are cached under
`view_cache_<host>_<language>_<method>_<full path>_<role>`, where role is `anon`, `auth` or `staff`.

```bash
# run in production shell
from django.core.cache import cache

# Empty specific cache entry
cache.delete("view_cache_de.openlegaldata.io_de_GET_/law/gg/_anon")

# List cached pages (django-redis only)
list(cache.iter_keys("view_cache_*_/law/gg/*", itersize=5000))

# Drop the cached pages of one law book (book page, sections, all revisions)
from oldp.apps.laws.cache import invalidate_law_pages
invalidate_law_pages("gg", include_index=True)

# Empty all cache
cache.clear()
```

Saving or deleting a `LawBook` or `Law` drops the cached pages of its book automatically
(`oldp/apps/laws/cache.py`); a `LawBook` change also drops the law index pages. This needs the
django-redis backend; other backends skip it and the entries expire after `CACHE_TTL`. Bulk
updates with `QuerySet.update()` send no signals, so call `invalidate_law_pages` yourself after them.

## Flatpages

```
/imprint/
/privacy/
/api/
```

## Sitemaps

Sitemaps are rendered to static files by `python manage.py generate_sitemaps`.
See [sitemap-xml.md](sitemap-xml.md).


## Generate UML diagram from models

```
apt-get install python-pygraphviz
pip install django-extensions
# add 'django_extensions' to INSTALLED_APPS in settings.py
python manage.py graph_models trees -o test.png
```
