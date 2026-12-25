"""What of the database is public: the allowlist of the public-data sync.

A replica (docs/replica.md) receives a copy of the public data and nothing
else. This module is the single place that says what "public" means:

- :data:`EXPORTED` lists the models that are exported, and for each one the
  **fields** that are exported, the rule that decides which **rows** are
  public, and what happens to a foreign key whose target is not public.
  A field that is not listed is not exported. A timestamp is exported as
  its day only (``rows.export_value``).
- :data:`REPLICA_LOCAL` lists the models whose rows never leave a server and
  that a replica fills itself (users, tokens, sessions).
- :data:`WITHHELD` lists the models that are neither exported nor used on a
  replica.

Every model and every field of the project must be classified here.
``tests/test_public_spec.py`` fails for a model or field that is not, so a
new column cannot reach a replica, or silently stay behind, without a
decision in a reviewed change to this file.

Changing this file changes what leaves the server. The database triggers are
generated from it; after a change run ``makemigrations``-style by adding a
migration that calls ``triggers.install`` (see docs/snapshots.md).
"""

from dataclasses import dataclass, field
from functools import cache
from types import MappingProxyType
from typing import Any

from django.apps import apps

ACCEPTED = "accepted"

# What to do with a foreign key when the row it points to is not public.
ALWAYS = "always"  # the target model has no hidden rows
REQUIRE = "require"  # this row is public only together with the target
NULL = "null"  # export NULL instead
DEFAULT = "default"  # export the target model's DEFAULT_ID instead
LINKS = "links"  # the target is public because this row is (see linked_from)


@dataclass(frozen=True)
class Relation:
    """A foreign key of an exported model.

    Attributes:
        field: Name of the foreign key field.
        target: Label of the model it points to (must be exported).
        rule: One of ``ALWAYS``, ``REQUIRE``, ``NULL``, ``DEFAULT``, ``LINKS``.
    """

    field: str
    target: str
    rule: str


@dataclass(frozen=True)
class ModelSpec:
    """An exported model.

    Attributes:
        label: ``app_label.ModelName``.
        fields: Names of the exported fields, without the primary key.
        withheld: Fields that are never exported, each with the reason. On a
            replica they hold a neutral value (NULL, the default or empty).
        visible_when: Field values a row must have to be public, e.g.
            ``{"review_status": "accepted"}``. Empty: no own condition.
        relations: The rule for every exported foreign key.
        linked_from: Labels of models with a ``LINKS`` relation to this one.
            If set, a row is public when at least one public row links to it.
        parent: Every delta carries the complete list of this model's public
            primary keys, as a net under the change capture.
        indexed: The model has search documents.
        placeholder: Field values that stand in for the row with the model's
            ``DEFAULT_ID`` when that row is not public. Other rows point to
            it through ``DEFAULT`` relations, so it must always exist.
    """

    label: str
    fields: tuple[str, ...]
    withheld: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    visible_when: MappingProxyType = field(default_factory=lambda: MappingProxyType({}))
    relations: tuple[Relation, ...] = ()
    linked_from: tuple[str, ...] = ()
    parent: bool = False
    indexed: bool = False
    placeholder: MappingProxyType | None = None

    @property
    def model(self):
        """The model class."""
        return apps.get_model(self.label)

    @property
    def table(self) -> str:
        """The database table."""
        return self.model._meta.db_table

    def relation(self, field_name: str) -> Relation | None:
        """The relation of a field, or None for a field that is no foreign key."""
        for relation in self.relations:
            if relation.field == field_name:
                return relation
        return None

    def visibility_fields(self) -> tuple[str, ...]:
        """Fields whose change can turn a row public or hidden."""
        required = tuple(r.field for r in self.relations if r.rule == REQUIRE)
        return tuple(self.visible_when) + required


def _spec(label, fields, **options) -> ModelSpec:
    for name in ("withheld", "visible_when", "placeholder"):
        if options.get(name) is not None:
            options[name] = MappingProxyType(dict(options[name]))
    return ModelSpec(label=label, fields=tuple(fields), **options)


_TOKEN = "links content to the API token, and so the user, that created it"

#: The exported models, in an order in which every foreign key points to a
#: model further up (or to the model itself).
EXPORTED: tuple[ModelSpec, ...] = (
    _spec("courts.Country", ["name", "code"]),
    _spec(
        "courts.State",
        ["name", "country", "slug"],
        relations=(Relation("country", "courts.Country", ALWAYS),),
    ),
    _spec(
        "courts.City",
        ["name", "state"],
        relations=(Relation("state", "courts.State", ALWAYS),),
    ),
    _spec(
        "courts.Court",
        [
            "name",
            "aliases",
            "court_type",
            "updated_date",
            "created_date",
            "review_status",
            "city",
            "state",
            "code",
            "slug",
            "jurisdiction",
            "level_of_appeal",
            "description",
            "homepage",
            "street_address",
            "postal_code",
            "address_locality",
            "telephone",
            "fax_number",
            "email",
        ],
        withheld={
            "created_by_token": _TOKEN,
            "image": "a media file, which the export does not carry",
            "wikipedia_title": (
                "used only to fetch the description on the exporting server; "
                "shown nowhere"
            ),
        },
        visible_when={"review_status": ACCEPTED},
        relations=(
            Relation("city", "courts.City", ALWAYS),
            Relation("state", "courts.State", ALWAYS),
        ),
        parent=True,
        placeholder={
            "name": "Unknown court",
            "code": "unknown",
            "slug": "unknown",
            "state": 1,
            "review_status": ACCEPTED,
            "description": "",
        },
    ),
    _spec(
        "sources.Source",
        ["name", "homepage", "private"],
        # The model's own flag: private sources are not shown on the website.
        visible_when={"private": False},
        placeholder={"name": "unknown", "homepage": "", "private": True},
    ),
    _spec("topics.Topic", ["title", "slug", "created_date", "updated_date"]),
    _spec(
        "laws.LawBook",
        [
            "title",
            "code",
            "slug",
            "order",
            "revision_date",
            "latest",
            "created_date",
            "updated_date",
            "review_status",
            "changelog",
            "footnotes",
            "sections",
        ],
        withheld={"created_by_token": _TOKEN},
        # All accepted revisions, not only the latest: the API serves them all.
        visible_when={"review_status": ACCEPTED},
        parent=True,
    ),
    _spec(
        "laws.LawBook_topics",
        ["lawbook", "topic"],
        relations=(
            Relation("lawbook", "laws.LawBook", REQUIRE),
            Relation("topic", "topics.Topic", ALWAYS),
        ),
    ),
    _spec(
        "laws.Law",
        [
            "book",
            "created_date",
            "updated_date",
            "content",
            "title",
            "slug",
            "section",
            "amtabk",
            "kurzue",
            "doknr",
            "footnotes",
            "order",
            "previous",
            "review_status",
            "references_extracted_at",
        ],
        withheld={"created_by_token": _TOKEN},
        visible_when={"review_status": ACCEPTED},
        relations=(
            Relation("book", "laws.LawBook", REQUIRE),
            Relation("previous", "laws.Law", NULL),
        ),
        parent=True,
        indexed=True,
    ),
    _spec(
        "cases.Case",
        [
            "source",
            "title",
            "slug",
            "court",
            "court_jurisdiction",
            "court_level_of_appeal",
            "court_chamber",
            "date",
            "created_date",
            "updated_date",
            "file_number",
            "type",
            "references_extracted_at",
            "citing_cases_count",
            "review_status",
            "abstract",
            "content",
            "ecli",
        ],
        withheld={
            "raw": (
                "original crawler HTML; not served anywhere, and it can hold "
                "text that was redacted from content"
            ),
            "review_note": "internal note of the reviewer",
            "review_date": "internal review book-keeping",
            "source_url": "address the text was fetched from; internal",
            "source_file": "crawler internal; a media file",
            "court_raw": "crawler internal",
            "pdf_url": "crawler internal",
            "preceding_cases_raw": "crawler internal",
            "following_cases_raw": "crawler internal",
            "created_by_token": _TOKEN,
        },
        visible_when={"review_status": ACCEPTED},
        relations=(
            Relation("source", "sources.Source", DEFAULT),
            Relation("court", "courts.Court", DEFAULT),
        ),
        parent=True,
        indexed=True,
    ),
    _spec(
        "cases.Case_preceding_cases",
        ["from_case", "to_case"],
        relations=(
            Relation("from_case", "cases.Case", REQUIRE),
            Relation("to_case", "cases.Case", REQUIRE),
        ),
    ),
    _spec(
        "cases.Case_following_cases",
        ["from_case", "to_case"],
        relations=(
            Relation("from_case", "cases.Case", REQUIRE),
            Relation("to_case", "cases.Case", REQUIRE),
        ),
    ),
    _spec(
        "cases.RelatedCase",
        ["score", "seed_content", "related_content"],
        relations=(
            Relation("seed_content", "cases.Case", REQUIRE),
            Relation("related_content", "cases.Case", REQUIRE),
        ),
    ),
    _spec(
        "laws.RelatedLaw",
        ["score", "seed_content", "related_content"],
        relations=(
            Relation("seed_content", "laws.Law", REQUIRE),
            Relation("related_content", "laws.Law", REQUIRE),
        ),
    ),
    _spec(
        "references.CaseReferenceMarker",
        ["text", "start", "end", "line_number", "referenced_by"],
        relations=(Relation("referenced_by", "cases.Case", REQUIRE),),
    ),
    _spec(
        "references.LawReferenceMarker",
        ["text", "start", "end", "line_number", "referenced_by"],
        relations=(Relation("referenced_by", "laws.Law", REQUIRE),),
    ),
    _spec(
        "references.Reference",
        ["law", "case", "law_book_slug", "law_section_slug", "to", "to_hash"],
        relations=(
            # The citation text in ``to`` stays; only the link is dropped.
            Relation("law", "laws.Law", NULL),
            Relation("case", "cases.Case", NULL),
        ),
        # A reference has no owner of its own. It is public when a marker of
        # a public case or law uses it.
        linked_from=("references.ReferenceFromCase", "references.ReferenceFromLaw"),
    ),
    _spec(
        "references.ReferenceFromCase",
        ["reference", "marker"],
        relations=(
            Relation("reference", "references.Reference", LINKS),
            Relation("marker", "references.CaseReferenceMarker", REQUIRE),
        ),
    ),
    _spec(
        "references.ReferenceFromLaw",
        ["reference", "marker"],
        relations=(
            Relation("reference", "references.Reference", LINKS),
            Relation("marker", "references.LawReferenceMarker", REQUIRE),
        ),
    ),
)

#: Models whose rows belong to the server they are on. They are never
#: exported, and a replica fills them itself. The value says why, and whether
#: the rows are part of a replica's identity backup: what must survive a
#: rebuild so that users can still sign in and their clients stay connected.
REPLICA_LOCAL: dict[str, tuple[str, bool]] = {
    "auth.User": ("user accounts", True),
    "auth.Group": ("user groups", True),
    "auth.Group_permissions": ("user groups", True),
    "auth.User_groups": ("user groups", True),
    "auth.User_user_permissions": ("user permissions", True),
    # Recreated by migrate, but with ids of its own: the rows of users'
    # and groups' permissions point to these ids, so they are kept together.
    "auth.Permission": ("permission catalogue that user rows point to", True),
    "contenttypes.ContentType": ("model catalogue that permissions point to", True),
    "account.EmailAddress": ("email addresses of users", True),
    "account.EmailConfirmation": ("pending email confirmations", True),
    "accounts.UserProfile": ("profile of a user", True),
    "accounts.APIToken": ("API tokens of users", True),
    "accounts.APITokenPermission": ("permission catalogue of API tokens", True),
    "accounts.APITokenPermissionGroup": ("permission groups of API tokens", True),
    "accounts.APITokenPermissionGroup_permissions": (
        "permission groups of API tokens",
        True,
    ),
    "authtoken.Token": ("legacy API tokens of users", True),
    "oauth2_provider.Application": ("OAuth clients registered by connectors", True),
    "oauth2_provider.AccessToken": ("OAuth tokens of users", True),
    "oauth2_provider.RefreshToken": ("OAuth tokens of users", True),
    "oauth2_provider.Grant": ("OAuth authorization codes", True),
    "oauth2_provider.IDToken": ("OAuth tokens of users", True),
    "oauth2_provider.DeviceGrant": ("OAuth device grants", True),
    "sessions.Session": ("browser sessions", True),
    "sites.Site": ("name and host of the server itself", False),
    "snapshots.DirtyRow": ("change capture of this server", False),
    "snapshots.RowState": ("sync book-keeping, rebuilt from the data", False),
    "snapshots.PendingIndex": ("sync book-keeping", False),
    # Not in the backup of the accounts: it belongs to the content it
    # describes and is saved and restored with it (see BASELINE_EXTRA).
    "snapshots.SnapshotState": ("position in the sequence of deltas", False),
    "usage.UsagePlan": ("limits that teams of users can have", True),
    "usage.Team": ("groups of users who share a budget", True),
    "usage.UsageDaily": ("counted requests per user and day", True),
    "usage.UsageFlushBatch": ("book-keeping of the request counting", True),
}

#: Replica-local models that a copy of a replica's content must hold next to
#: the exported tables, so that the copy knows which snapshot it stands at
#: and deltas can be applied to it.
BASELINE_EXTRA: tuple[str, ...] = (
    "snapshots.RowState",
    "snapshots.SnapshotState",
)

#: Models that are neither exported nor used on a replica, with the reason.
WITHHELD: dict[str, str] = {
    "annotations.AnnotationLabel": (
        "labels belong to users and can be private; a replica has no "
        "annotation endpoints"
    ),
    "annotations.CaseAnnotation": "user content, see AnnotationLabel",
    "annotations.CaseMarker": "user content, see AnnotationLabel",
    "references.CitationSuggestion": (
        "holds the proposing user and a free-text comment; what an accepted "
        "suggestion changes is in the exported Reference rows"
    ),
    "search.SearchQuery": "search terms typed by visitors",
    "admin.LogEntry": "audit trail of staff actions",
    "flatpages.FlatPage": "pages of the website; a replica has its own legal pages",
    "flatpages.FlatPage_sites": "see FlatPage",
    "accounts.NewsletterConsentText": "newsletter consent; no newsletter on a replica",
    "socialaccount.SocialAccount": "social logins of users; not offered on a replica",
    "socialaccount.SocialApp": "credentials of the social login providers",
    "socialaccount.SocialApp_sites": "see SocialApp",
    "socialaccount.SocialToken": "social login tokens of users",
}


@cache
def spec_for(label: str) -> ModelSpec:
    """The spec of an exported model.

    Raises:
        KeyError: If the model is not exported.
    """
    for spec in EXPORTED:
        if spec.label == label:
            return spec
    raise KeyError(label)


@cache
def spec_for_table(table: str) -> ModelSpec | None:
    """The spec of the exported model stored in ``table``, or None."""
    for spec in EXPORTED:
        if spec.table == table:
            return spec
    return None


def exported_tables() -> list[str]:
    """Database tables of the exported models, in export order."""
    return [spec.table for spec in EXPORTED]


#: The groups of tables a deployment of a replica handles differently.
TABLE_KINDS = {
    "content": (
        "filled by snapshots; the serving database user only reads them, and "
        "a content baseline is a dump of them"
    ),
    "backup": (
        "written by the replica itself and needed after a rebuild: accounts, "
        "tokens, OAuth clients, sessions, teams and counted requests"
    ),
    "local": "every table the replica writes itself, backed up or not",
    "unused": "neither exported nor used on a replica",
}


def tables(kind: str) -> list[str]:
    """Return the database tables of one of :data:`TABLE_KINDS`, sorted.

    Deployments read this through ``manage.py snapshot_tables`` to grant
    database rights and to choose the tables of each backup, so that a new
    table cannot be forgotten: the classification test fails for a model
    that is in none of the groups.
    """
    if kind == "content":
        labels = [spec.label for spec in EXPORTED] + list(BASELINE_EXTRA)
    elif kind == "backup":
        labels = [label for label, (_why, backup) in REPLICA_LOCAL.items() if backup]
    elif kind == "local":
        labels = [label for label in REPLICA_LOCAL if label not in BASELINE_EXTRA]
    elif kind == "unused":
        labels = list(WITHHELD)
    else:
        raise KeyError(f"No such group of tables: {kind!r}")
    by_label = {
        model._meta.label: model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
    }
    return sorted(by_label[label] for label in labels)


def exported_apps() -> list[str]:
    """App labels of the exported models, sorted.

    A snapshot can only be applied where these apps have the same migration
    state as on the server that wrote it.
    """
    return sorted({spec.label.split(".")[0] for spec in EXPORTED})


def referrers(label: str) -> list[tuple[ModelSpec, Relation]]:
    """Every exported relation that points to the model ``label``."""
    return [
        (spec, relation)
        for spec in EXPORTED
        for relation in spec.relations
        if relation.target == label
    ]


def neutral_value(model_field) -> Any:
    """The value a replica stores in a withheld column.

    NULL where the column allows it, else the field's default, else the
    empty value of its type.
    """
    if model_field.null:
        return None
    if model_field.has_default():
        return model_field.get_default()
    internal_type = model_field.get_internal_type()
    if internal_type in ("CharField", "TextField", "SlugField", "FileField"):
        return ""
    if internal_type == "BooleanField":
        return False
    return 0
