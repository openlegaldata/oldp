"""Access rules for the citation graph endpoints of the REST API."""

from django.conf import settings

from oldp.api.permissions import SignInPermission

#: Detail actions of the case and law viewsets that expose the citation graph.
CITATION_ACTIONS = frozenset({"references", "citing_cases", "citing_laws"})


def citations_require_login() -> bool:
    """True when the citation graph endpoints are restricted to signed-in users.

    Controlled by the ``API_CITATIONS_REQUIRE_AUTH`` setting (off by default).
    """
    return bool(getattr(settings, "API_CITATIONS_REQUIRE_AUTH", False))


def citation_request_requires_login(request) -> bool:
    """``bypass`` callable of ``cache_page_for_anonymous`` for case/law viewsets.

    These viewsets share one cached ``dispatch`` between open actions (list,
    detail) and the citation actions, so only requests routed to a citation
    action may skip the cache. A request without routing information counts as
    one: a needless cache miss is harmless, a leaked response is not.

    Args:
        request: The Django request, before DRF has resolved the action.

    Returns:
        True if the request targets a citation action that needs a login.
    """
    if not citations_require_login():
        return False
    match = getattr(request, "resolver_match", None)
    actions = getattr(getattr(match, "func", None), "actions", None)
    if actions is None:
        return True
    return not CITATION_ACTIONS.isdisjoint(actions.values())


class CitationAccessPermission(SignInPermission):
    """Opens the citation graph to everyone, or only to signed-in users.

    See ``API_CITATIONS_REQUIRE_AUTH``.
    """

    code = "citations_authentication_required"
    subject = "The citation API is"

    def sign_in_required(self) -> bool:
        return citations_require_login()
