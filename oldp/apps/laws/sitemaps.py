from django.contrib.sitemaps import GenericSitemap

from oldp.apps.laws.models import Law


class LawSitemap(GenericSitemap):
    """Accepted sections of the latest book revisions.

    Rendered by ``manage.py generate_sitemaps``. Ordered by pk for stable
    pages; only the columns the URL needs are loaded.

    No ``lastmod``: a new book revision stores every section as a new row, so
    ``updated_date`` is the import time for the whole book, whether or not
    the section's text changed. A wrong date is worse than none.
    """

    def __init__(self):
        # Sitemaps run anonymously: get_queryset(request=None) returns
        # accepted-only, hiding pending/rejected laws from public crawlers.
        super().__init__(
            {
                "queryset": Law.get_queryset()
                .select_related("book")
                .filter(book__latest=True)
                .only("pk", "slug", "book__slug")
                .order_by("pk"),
            },
            priority=0.9,
        )
