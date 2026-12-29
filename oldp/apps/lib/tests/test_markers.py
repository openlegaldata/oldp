"""Unit tests for the markers module.

Tests cover:
- BaseMarker class and its methods
- insert_markers function with various scenarios
- Marker overlap detection
"""

import logging
from unittest.mock import patch

from django.test import TestCase, tag

from oldp.apps.lib.markers import BaseMarker, insert_markers

logger = logging.getLogger(__name__)


class ConcreteMarker(BaseMarker):
    """Concrete implementation of BaseMarker for testing."""

    def __init__(self, start: int, end: int, marker_id: str = "test"):
        self.start = start
        self.end = end
        self.marker_id = marker_id

    def get_start_position(self) -> int:
        return self.start

    def get_end_position(self) -> int:
        return self.end

    def get_marker_open_format(self) -> str:
        return "[ref={marker_id}]"

    def get_marker_close_format(self) -> str:
        return "[/ref]"


@tag("lib", "markers")
class BaseMarkerTestCase(TestCase):
    """Tests for the BaseMarker abstract class."""

    def test_get_marker_open(self):
        """Test that get_marker_open formats the open tag correctly."""
        marker = ConcreteMarker(0, 5, marker_id="abc123")
        self.assertEqual(marker.get_marker_open(), "[ref=abc123]")

    def test_get_marker_close(self):
        """Test that get_marker_close formats the close tag correctly."""
        marker = ConcreteMarker(0, 5, marker_id="abc123")
        self.assertEqual(marker.get_marker_close(), "[/ref]")

    def test_insert_marker_basic(self):
        """Test inserting a marker into content."""
        content = "Hello World"
        marker = ConcreteMarker(0, 5, marker_id="test")

        result, offset = marker.insert_marker(content, 0)

        self.assertEqual(result, "[ref=test]Hello[/ref] World")
        self.assertEqual(offset, len("[ref=test]") + len("[/ref]"))

    def test_insert_marker_middle_of_content(self):
        """Test inserting a marker in the middle of content."""
        content = "Hello beautiful World"
        marker = ConcreteMarker(6, 15, marker_id="mid")

        result, offset = marker.insert_marker(content, 0)

        self.assertEqual(result, "Hello [ref=mid]beautiful[/ref] World")

    def test_insert_marker_with_offset(self):
        """Test inserting a marker with an existing offset."""
        content = "[ref=first]Hello[/ref] World"
        marker = ConcreteMarker(6, 11, marker_id="second")
        initial_offset = len("[ref=first]") + len("[/ref]")

        # After first marker, "World" starts at position 6 + initial_offset
        result, offset = marker.insert_marker(content, initial_offset)

        # The marker should be inserted accounting for the offset
        self.assertIn("[ref=second]", result)
        self.assertIn("[/ref]", result)

    def test_insert_marker_at_end(self):
        """Test inserting a marker at the end of content."""
        content = "Hello World"
        marker = ConcreteMarker(6, 11, marker_id="end")

        result, offset = marker.insert_marker(content, 0)

        self.assertEqual(result, "Hello [ref=end]World[/ref]")


@tag("lib", "markers")
class InsertMarkersTestCase(TestCase):
    """Tests for the insert_markers function."""

    def test_insert_markers_empty_list(self):
        """Test with no markers."""
        content = "Hello World"
        result = insert_markers(content, [])

        self.assertEqual(result, content)

    def test_insert_markers_single_marker(self):
        """Test with a single marker."""
        content = "Hello World"
        markers = [ConcreteMarker(0, 5, marker_id="1")]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=1]Hello[/ref] World")

    def test_insert_markers_multiple_non_overlapping(self):
        """Test with multiple non-overlapping markers."""
        content = "Hello beautiful World"
        markers = [
            ConcreteMarker(0, 5, marker_id="1"),
            ConcreteMarker(16, 21, marker_id="2"),
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=1]Hello[/ref] beautiful [ref=2]World[/ref]")

    def test_insert_markers_sorted_by_position(self):
        """Test that markers are sorted by position regardless of input order."""
        content = "Hello beautiful World"
        # Markers provided in reverse order
        markers = [
            ConcreteMarker(16, 21, marker_id="2"),
            ConcreteMarker(0, 5, marker_id="1"),
        ]

        result = insert_markers(content, markers)

        # Should be sorted and applied correctly
        self.assertEqual(result, "[ref=1]Hello[/ref] beautiful [ref=2]World[/ref]")

    @patch("oldp.apps.lib.markers.logger")
    def test_insert_markers_overlapping_previous(self, mock_logger):
        """Test that overlapping markers are logged and skipped."""
        content = "Hello World"
        markers = [
            ConcreteMarker(0, 7, marker_id="1"),  # "Hello W"
            ConcreteMarker(5, 11, marker_id="2"),  # " World" - overlaps
        ]

        result = insert_markers(content, markers)

        # Both markers are skipped due to overlap detection
        # First marker overlaps with next, second overlaps with previous
        mock_logger.error.assert_called()
        # Neither marker should be inserted due to overlap
        self.assertNotIn("[ref=1]", result)
        self.assertNotIn("[ref=2]", result)
        self.assertEqual(result, "Hello World")

    @patch("oldp.apps.lib.markers.logger")
    def test_insert_markers_overlapping_next(self, mock_logger):
        """Test that overlapping markers with next are detected."""
        content = "Hello World"
        # These markers overlap
        markers = [
            ConcreteMarker(0, 8, marker_id="1"),  # "Hello Wo"
            ConcreteMarker(6, 11, marker_id="2"),  # "World" - overlaps with previous
        ]

        _ = insert_markers(content, markers)

        # An error should be logged
        mock_logger.error.assert_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_insert_markers_adjacent_both_rendered(self, mock_logger):
        """Adjacent markers (prev_end == next_start) are NOT overlapping.

        Spans are end-exclusive (``content[start:end]`` half-open
        slices), so ``[0, 5)`` and ``[5, 10)`` touch at position 5 but
        share no character. Both must render — neither is dropped and no
        overlap error is logged.

        Regression: previously the guard used ``>=`` / ``<=``, so it
        misfired on the touching boundary and dropped *both* reference
        links, logging spurious ``Marker overlaps`` errors on touching
        spans such as ``4187-4204`` then ``4204-4221``.
        """
        content = "HelloWorld"
        markers = [
            ConcreteMarker(0, 5, marker_id="1"),  # "Hello" ends at 5
            ConcreteMarker(5, 10, marker_id="2"),  # "World" starts at 5
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=1]Hello[/ref][ref=2]World[/ref]")
        mock_logger.error.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_insert_markers_touching_spans_like_prod(self, mock_logger):
        """Touching, end-exclusive spans render both citations (no drop).

        Mirrors observed touching spans ``4187-4204`` then ``4204-4221``
        (each 17 chars, end-exclusive, touching at 4204): both reference
        links must be preserved, not dropped as a false overlap.
        """
        content = "x" * 4187 + "A" * 17 + "B" * 17 + "y" * 10
        markers = [
            ConcreteMarker(4187, 4204, marker_id="a"),  # [4187, 4204)
            ConcreteMarker(4204, 4221, marker_id="b"),  # [4204, 4221)
        ]

        result = insert_markers(content, markers)

        self.assertIn("[ref=a]" + "A" * 17 + "[/ref]", result)
        self.assertIn("[ref=b]" + "B" * 17 + "[/ref]", result)
        mock_logger.error.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_insert_markers_one_char_overlap_still_dropped(self, mock_logger):
        """A true overlap (one shared character) is still dropped + logged.

        ``[0, 6)`` and ``[5, 10)`` share position 5, so they genuinely
        overlap. The strict ``>`` / ``<`` boundary must keep dropping
        these (the fix narrows the guard to true overlaps only — it does
        not disable overlap detection).
        """
        content = "HelloWorld"
        markers = [
            ConcreteMarker(0, 6, marker_id="1"),  # [0, 6)
            ConcreteMarker(5, 10, marker_id="2"),  # [5, 10) - shares index 5
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result, "HelloWorld")
        mock_logger.error.assert_called()

    def test_insert_markers_non_adjacent_sequential(self):
        """Test that non-adjacent sequential markers work correctly."""
        content = "Hello World"
        markers = [
            ConcreteMarker(0, 5, marker_id="1"),  # "Hello" ends at 5
            ConcreteMarker(6, 11, marker_id="2"),  # "World" starts at 6 (gap of 1)
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=1]Hello[/ref] [ref=2]World[/ref]")

    def test_insert_markers_three_markers(self):
        """Test with three non-overlapping markers."""
        content = "One Two Three"
        markers = [
            ConcreteMarker(0, 3, marker_id="a"),
            ConcreteMarker(4, 7, marker_id="b"),
            ConcreteMarker(8, 13, marker_id="c"),
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=a]One[/ref] [ref=b]Two[/ref] [ref=c]Three[/ref]")

    def test_insert_markers_empty_content(self):
        """Test with empty content."""
        content = ""
        markers = []

        result = insert_markers(content, markers)

        self.assertEqual(result, "")

    def test_insert_markers_special_characters(self):
        """Test markers around special characters."""
        content = "Hello & World <test>"
        markers = [ConcreteMarker(6, 7, marker_id="amp")]

        result = insert_markers(content, markers)

        self.assertEqual(result, "Hello [ref=amp]&[/ref] World <test>")


@tag("lib", "markers")
class InsertMarkersSinglePassTestCase(TestCase):
    """``insert_markers`` joins the pieces once. These tests pin its output
    to the earlier marker-by-marker splicing and its cost to a single pass.
    """

    @staticmethod
    def _splice_one_by_one(content, markers):
        """The earlier implementation, as the reference."""
        resolved = sorted(
            ((m.get_start_position(), m.get_end_position(), m) for m in markers),
            key=lambda triple: triple[0],
        )
        offset = 0
        result = content
        for i, (start, end, marker) in enumerate(resolved):
            if i > 0 and resolved[i - 1][1] > start:
                continue
            if i + 1 < len(resolved) and resolved[i + 1][0] < end:
                continue
            a, b = start + offset, end + offset
            opening, closing = marker.get_marker_open(), marker.get_marker_close()
            offset += len(opening) + len(closing)
            result = result[:a] + opening + result[a:b] + closing + result[b:]
        return result

    @patch("oldp.apps.lib.markers.logger")
    def test_same_output_as_splicing_for_random_markers(self, _mock_logger):
        import random

        rng = random.Random(20261229)
        content = "".join(rng.choice("abcdefgh <>&;§äöü\n") for _ in range(3000))
        for round_no in range(200):
            markers = []
            for n in range(rng.randint(0, 40)):
                start = rng.randint(0, len(content))
                end = min(len(content), start + rng.randint(0, 60))
                markers.append(ConcreteMarker(start, end, marker_id=f"{round_no}-{n}"))
            self.assertEqual(
                insert_markers(content, list(markers)),
                self._splice_one_by_one(content, markers),
                msg=f"round {round_no}",
            )

    def test_many_markers_on_a_long_text(self):
        """5,000 markers on 2 MB: content before, between and after the
        markers is kept, and every marker is rendered once.
        """
        word = "x" * 399 + " "
        content = word * 5000
        markers = [
            ConcreteMarker(i * 400, i * 400 + 10, marker_id=str(i)) for i in range(5000)
        ]

        result = insert_markers(content, markers)

        self.assertEqual(result.count("[ref="), 5000)
        self.assertEqual(result.count("[/ref]"), 5000)
        self.assertEqual(result.replace("[/ref]", "").count("x"), content.count("x"))
        self.assertTrue(result.startswith("[ref=0]xxxxxxxxxx[/ref]x"))
        self.assertTrue(result.endswith("x "))


class ExpectedTextMarker(BaseMarker):
    """Marker that carries a plain-text expectation for the (start, end) slice.

    Models :class:`oldp.apps.references.models.ReferenceMarker`: the
    citation text is captured at extraction time and the render-time
    integrity guard compares it against ``content[start:end]``.
    """

    def __init__(self, start: int, end: int, text: str, marker_id: str = "test"):
        self.start = start
        self.end = end
        self.text = text
        self.marker_id = marker_id

    def get_start_position(self) -> int:
        return self.start

    def get_end_position(self) -> int:
        return self.end

    def get_expected_text(self) -> str:
        return self.text

    def get_marker_open_format(self) -> str:
        return "[ref={marker_id}]"

    def get_marker_close_format(self) -> str:
        return "[/ref]"


@tag("lib", "markers")
class IntegrityGuardTestCase(TestCase):
    """Tests for the stale-marker integrity guard in ``insert_markers``."""

    def test_matching_text_is_inserted(self):
        """Marker whose stored slice matches its ``text`` renders normally."""
        content = "Citation: § 25 StVG here"
        markers = [ExpectedTextMarker(10, 19, text="§ 25 StVG", marker_id="ok")]

        result = insert_markers(content, markers)

        self.assertEqual(result, "Citation: [ref=ok]§ 25 StVG[/ref] here")

    @patch("oldp.apps.lib.markers.logger")
    def test_stale_offsets_skip_marker(self, mock_logger):
        """Marker whose slice mismatches ``text`` is skipped, not rendered."""
        # Simulates the prod bug: the stored marker text is "§ 25 StVG"
        # but ``case.content`` was modified so (start, end) now slices
        # an unrelated word fragment.
        content = "Some completely different text here"
        markers = [ExpectedTextMarker(5, 14, text="§ 25 StVG", marker_id="stale")]

        result = insert_markers(content, markers)

        self.assertEqual(result, content)
        mock_logger.warning.assert_called_once()
        # The warning should mention the expected text and what was found.
        args = mock_logger.warning.call_args.args
        self.assertIn("§ 25 StVG", args)

    def test_slice_with_html_entities_matches_plain_text(self):
        """Raw slice with HTML entities normalizes to plain text before compare.

        Reflects how OLDP stores marker offsets: refex's
        ``map_span_to_raw`` returns positions into raw HTML, so
        ``content[start:end]`` can contain ``&#167;`` while ``marker.text``
        holds the decoded ``§``. The guard must accept the match.
        """
        content = "Citation: &#167; 130a Satz 1 VwGO here"
        end = len("Citation: &#167; 130a Satz 1 VwGO")
        markers = [
            ExpectedTextMarker(10, end, text="§ 130a Satz 1 VwGO", marker_id="ent")
        ]

        result = insert_markers(content, markers)

        self.assertIn("[ref=ent]&#167; 130a Satz 1 VwGO[/ref]", result)

    def test_slice_with_inline_tags_matches_after_strip(self):
        """Inline HTML tags inside the slice (RDFa span wrappers etc.)
        are stripped before comparison.
        """
        content = 'See <span class="rdfa">§ 25 StVG</span> for details'
        start = content.index("<span")
        end = content.index("</span>") + len("</span>")
        markers = [ExpectedTextMarker(start, end, text="§ 25 StVG", marker_id="rdfa")]

        result = insert_markers(content, markers)

        self.assertIn('[ref=rdfa]<span class="rdfa">§ 25 StVG</span>[/ref]', result)

    def test_marker_without_expected_text_still_renders(self):
        """``BaseMarker.get_expected_text`` defaults to ``None`` → no check.

        Annotation markers (``CaseMarker``) don't persist a canonical
        text and must keep working unchanged.
        """
        content = "Annotation target here"
        markers = [ConcreteMarker(0, 10, marker_id="ann")]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=ann]Annotation[/ref] target here")


@tag("lib", "markers")
class StaleMarkerReanchorTestCase(TestCase):
    """Fuzzy re-anchor for stale offsets that still appear in content."""

    def test_offset_drift_recovered_by_literal_search(self):
        """A small offset shift on a unique citation is recovered."""
        content = "PREFIX prepended. See § 25 StVG for details."
        # Marker offsets were captured before "PREFIX prepended. " was added
        stored_start = content.index("§ 25 StVG") - len("PREFIX prepended. ")
        stored_end = stored_start + len("§ 25 StVG")
        markers = [
            ExpectedTextMarker(
                stored_start, stored_end, text="§ 25 StVG", marker_id="r"
            )
        ]

        result = insert_markers(content, markers)

        self.assertIn("[ref=r]§ 25 StVG[/ref]", result)

    def test_entity_encoded_content_recovered(self):
        """Stored slice is in plain text but live content has ``&#167;``.

        Mirrors the prod BGH case where api-time extraction wrote
        marker.text='§ 134 BGB' but stored content keeps the entity
        encoded as ``&#167; 134 BGB`` (length 14 vs 9 → offsets shift
        by 5/case occurrence).
        """
        content = "Vorne &#167; 134 BGB Hinten"
        # Pretend offsets were stored against the decoded form
        hint = 6  # roughly where the &#167; entity starts
        markers = [
            ExpectedTextMarker(
                hint, hint + len("§ 134 BGB"), text="§ 134 BGB", marker_id="x"
            )
        ]

        result = insert_markers(content, markers)

        self.assertIn("[ref=x]&#167; 134 BGB[/ref]", result)

    def test_multiple_candidates_picks_nearest_to_hint(self):
        """Same citation appearing twice: hint-distance picks the right one."""
        content = "First occurrence § 25 StVG here, second occurrence § 25 StVG there."
        # Two markers: one near the first occurrence, one near the second
        first_pos = content.index("§ 25 StVG")
        second_pos = content.rindex("§ 25 StVG")
        # Both stored offsets drift by -3 chars (simulating a small prefix
        # change since extraction):
        markers = [
            ExpectedTextMarker(
                first_pos - 3, first_pos - 3 + 9, text="§ 25 StVG", marker_id="a"
            ),
            ExpectedTextMarker(
                second_pos - 3, second_pos - 3 + 9, text="§ 25 StVG", marker_id="b"
            ),
        ]

        result = insert_markers(content, markers)

        # Both citations should be wrapped (one with each marker_id)
        self.assertIn("[ref=a]§ 25 StVG[/ref]", result)
        self.assertIn("[ref=b]§ 25 StVG[/ref]", result)

    def test_unrecoverable_marker_still_skipped(self):
        """When the citation no longer exists in content, skip (no broken anchor)."""
        content = "Some completely different text here"
        markers = [ExpectedTextMarker(5, 14, text="§ 25 StVG", marker_id="gone")]

        result = insert_markers(content, markers)

        # Content rendered unchanged — guard preserved
        self.assertEqual(result, content)

    def test_nbsp_entity_inversion_handled(self):
        r"""``\xa0`` in marker text maps to ``&#160;`` in stored content."""
        content = "Siehe &#167;&#160;130a Satz&#160;1 VwGO unten."
        # Hint near where the entity-encoded citation starts
        marker_text = "§\xa0130a Satz\xa01 VwGO"
        markers = [
            ExpectedTextMarker(0, len(marker_text), text=marker_text, marker_id="nbsp")
        ]

        result = insert_markers(content, markers)

        self.assertIn("[ref=nbsp]&#167;&#160;130a Satz&#160;1 VwGO[/ref]", result)


def _extracted_marker(raw: str, citation: str, marker_id: str, occurrence: int = 0):
    """Build a marker the way reference extraction stores it.

    Mirrors ``ExtractRefs.save_citations``: refex extracts from its
    plain-text projection of the HTML, ``marker.text`` is the plain span
    text and the offsets are mapped back to ``raw`` via ``map_span_to_raw``.
    """
    from refex.citations import Span
    from refex.document import Document, map_span_to_raw

    document = Document(raw=raw, format="html")
    start = -1
    for _ in range(occurrence + 1):
        start = document.text.index(citation, start + 1)
    span = Span(start=start, end=start + len(citation), text=citation)
    raw_span = map_span_to_raw(span, document)
    return ExpectedTextMarker(
        raw_span.start, raw_span.end, text=citation, marker_id=marker_id
    )


@tag("lib", "markers")
class ExtractedMarkerIntegrityTestCase(TestCase):
    """Markers stored by extraction must pass the render-time integrity check.

    The expected text is refex's normalized form (block tags → newline,
    whitespace runs collapsed), so a raw slice that differs only in
    whitespace is correct and must render — not be skipped as stale.
    """

    @patch("oldp.apps.lib.markers.logger")
    def test_doubled_space_in_raw_html(self, mock_logger):
        raw = "<p>Nach § 305b Abs.  2 BGB gilt dies.</p>"
        marker = _extracted_marker(raw, "§ 305b Abs. 2 BGB", "ws")

        result = insert_markers(raw, [marker])

        self.assertIn("[ref=ws]§ 305b Abs.  2 BGB[/ref]", result)
        mock_logger.warning.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_citation_spanning_block_boundary(self, mock_logger):
        raw = "<p>7<br>Am 18.06.2019 erging der Bescheid.</p>"
        marker = _extracted_marker(raw, "7\nAm 18.06", "nl")

        result = insert_markers(raw, [marker])

        self.assertIn("[ref=nl]7<br>Am 18.06[/ref]", result)
        mock_logger.warning.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_entity_encoded_last_character(self, mock_logger):
        raw = "<p>Nach § 1 Abs 1 GO&Auml; ist das zulässig.</p>"
        marker = _extracted_marker(raw, "§ 1 Abs 1 GOÄ", "ent")

        result = insert_markers(raw, [marker])

        self.assertIn("[ref=ent]§ 1 Abs 1 GO&Auml;[/ref]", result)
        mock_logger.warning.assert_not_called()

    def test_cut_entity_not_extended_for_literal_ampersand(self):
        content = "A & B; § 25 StVG"
        markers = [ExpectedTextMarker(0, 3, text="A &", marker_id="amp")]

        result = insert_markers(content, markers)

        self.assertEqual(result, "[ref=amp]A &[/ref] B; § 25 StVG")

    @patch("oldp.apps.lib.markers.logger")
    def test_whitespace_drift_does_not_steal_sibling_span(self, mock_logger):
        """The same citation twice, the second slice with a doubled space.

        It used to be treated as stale, re-anchored onto the *first*
        occurrence (nearest match) and then both links were dropped as
        overlapping. Now it renders in place, next to its sibling.
        """
        raw = (
            "<p>Gem. § 22 Abs. 3 UmwStG 1995 gilt A.</p>"
            "<p>Auch § 22 Abs. 3 UmwStG  1995 gilt B.</p>"
        )
        first = _extracted_marker(raw, "§ 22 Abs. 3 UmwStG 1995", "a")
        second = _extracted_marker(raw, "§ 22 Abs. 3 UmwStG 1995", "b", occurrence=1)

        result = insert_markers(raw, [first, second])

        self.assertIn("[ref=a]§ 22 Abs. 3 UmwStG 1995[/ref] gilt A.", result)
        self.assertIn("[ref=b]§ 22 Abs. 3 UmwStG  1995[/ref] gilt B.", result)
        mock_logger.error.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_stale_marker_not_reanchored_onto_verified_sibling(self, mock_logger):
        """Re-anchoring skips occurrences already held by a verified marker."""
        content = "Erst § 25 StVG hier. Dann § 25 StVG dort."
        first_pos = content.index("§ 25 StVG")
        second_pos = content.rindex("§ 25 StVG")
        verified = ExpectedTextMarker(
            first_pos, first_pos + 9, text="§ 25 StVG", marker_id="a"
        )
        # Stale offsets pointing right next to the first occurrence.
        stale = ExpectedTextMarker(
            first_pos + 1, first_pos + 10, text="§ 25 StVG", marker_id="b"
        )

        result = insert_markers(content, [verified, stale])

        self.assertEqual(result.count("[ref=a]"), 1)
        self.assertIn("[ref=a]§ 25 StVG[/ref] hier", result)
        self.assertIn("[ref=b]§ 25 StVG[/ref] dort", result)
        self.assertEqual(second_pos, content.rindex("§ 25 StVG"))
        mock_logger.error.assert_not_called()

    @patch("oldp.apps.lib.markers.logger")
    def test_stale_marker_skipped_when_only_match_is_taken(self, mock_logger):
        content = "Nur einmal § 25 StVG hier."
        pos = content.index("§ 25 StVG")
        verified = ExpectedTextMarker(pos, pos + 9, text="§ 25 StVG", marker_id="a")
        stale = ExpectedTextMarker(0, 9, text="§ 25 StVG", marker_id="b")

        result = insert_markers(content, [verified, stale])

        self.assertEqual(result, "Nur einmal [ref=a]§ 25 StVG[/ref] hier.")
        mock_logger.warning.assert_called_once()
        mock_logger.error.assert_not_called()


@tag("lib", "markers")
class CustomMarkerFormatTestCase(TestCase):
    """Tests for custom marker formats."""

    def test_custom_html_marker(self):
        """Test a marker with HTML-style formatting."""

        class HtmlMarker(BaseMarker):
            def __init__(self, start, end, css_class="highlight"):
                self.start = start
                self.end = end
                self.css_class = css_class

            def get_start_position(self):
                return self.start

            def get_end_position(self):
                return self.end

            def get_marker_open_format(self):
                return '<span class="{css_class}">'

            def get_marker_close_format(self):
                return "</span>"

        content = "Important text here"
        marker = HtmlMarker(0, 9, css_class="important")

        result, _ = marker.insert_marker(content, 0)

        self.assertEqual(result, '<span class="important">Important</span> text here')

    def test_custom_marker_with_uuid(self):
        """Test a marker with UUID formatting."""

        class UuidMarker(BaseMarker):
            def __init__(self, start, end, uuid):
                self.start = start
                self.end = end
                self.uuid = uuid

            def get_start_position(self):
                return self.start

            def get_end_position(self):
                return self.end

            def get_marker_open_format(self):
                return '[link id="{uuid}"]'

            def get_marker_close_format(self):
                return "[/link]"

        content = "Click here"
        marker = UuidMarker(0, 5, uuid="550e8400-e29b-41d4-a716-446655440000")

        result, _ = marker.insert_marker(content, 0)

        self.assertEqual(
            result,
            '[link id="550e8400-e29b-41d4-a716-446655440000"]Click[/link] here',
        )
