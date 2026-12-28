"""Offline unit tests for plate_core.discussions (Hardening #1616, part of #329).

No network, no subprocess: plate_core.discussions._get_gh is patched with a fake
client and resolve_repo is patched with a deterministic stub.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from plate_core.discussions import (
    Discussion,
    DiscussionComment,
    add_discussion_comment,
    create_discussion,
    get_discussion,
    list_discussion_categories,
    list_discussion_comments,
    list_discussions,
    list_open_ideas,
)

TARGET = "owner/name"


class FakeGh:
    def __init__(
        self,
        api_result=None,
        discussion=None,
        add_result=None,
        categories=None,
        create_result=None,
    ):
        self.api_result = api_result
        self.discussion = discussion
        self.add_result = add_result
        self.categories = categories if categories is not None else []
        self.create_result = create_result
        self.api_calls = []
        self.get_calls = []
        self.add_calls = []
        self.cat_calls = []
        self.create_calls = []

    def api(self, endpoint, method="GET", fields=None):
        self.api_calls.append((endpoint, method, fields))
        return self.api_result

    def get_discussion(self, owner, repo, number):
        self.get_calls.append((owner, repo, number))
        return self.discussion or {}

    def add_discussion_comment(self, owner, repo, number, body):
        self.add_calls.append((owner, repo, number, body))
        return self.add_result

    def list_discussion_categories(self, owner, repo):
        self.cat_calls.append((owner, repo))
        return self.categories

    def create_discussion(self, owner, repo, category_id, title, body):
        self.create_calls.append((owner, repo, category_id, title, body))
        return self.create_result


class PatchMixin(unittest.TestCase):
    def setUp(self):
        self.resolve_calls = []

        def fake_resolve(repo=None):
            self.resolve_calls.append(repo)
            return TARGET

        self._resolve_patch = patch(
            "plate_core.discussions.resolve_repo", side_effect=fake_resolve
        )
        self._resolve_patch.start()
        self.addCleanup(self._resolve_patch.stop)

    def use(self, gh):
        p = patch("plate_core.discussions._get_gh", return_value=gh)
        p.start()
        self.addCleanup(p.stop)
        return gh


class TestToDict(PatchMixin):
    def test_discussion_to_dict_omits_none_keeps_falsy(self):
        d = Discussion(
            number=1,
            title="",
            html_url="",
            state="",
            created_at="",
            updated_at="",
        )
        out = d.to_dict()
        self.assertNotIn("author", out)
        self.assertNotIn("body", out)
        self.assertNotIn("category", out)
        self.assertEqual(out["number"], 1)
        self.assertEqual(out["title"], "")
        self.assertEqual(out["comments_count"], 0)

    def test_discussion_to_dict_keeps_empty_strings_dicts_and_zero(self):
        d = Discussion(
            number=0,
            title="",
            html_url="",
            state="",
            created_at="",
            updated_at="",
            author="",
            body="",
            category={},
            comments_count=0,
        )
        out = d.to_dict()
        for key in (
            "number",
            "title",
            "html_url",
            "state",
            "created_at",
            "updated_at",
            "author",
            "body",
            "category",
            "comments_count",
        ):
            self.assertIn(key, out)
        self.assertEqual(out["category"], {})
        self.assertEqual(out["comments_count"], 0)
        self.assertEqual(out["author"], "")

    def test_discussion_comment_to_dict_keeps_none_fields(self):
        c = DiscussionComment(id=1, body="b", created_at="", author=None)
        out = c.to_dict()
        self.assertEqual(
            out, {"id": 1, "body": "b", "created_at": "", "author": None}
        )


class TestListDiscussions(PatchMixin):
    def test_default_pagination_endpoint(self):
        gh = self.use(FakeGh(api_result=[]))
        list_discussions(repo="owner/name")
        self.assertEqual(
            gh.api_calls, [("repos/owner/name/discussions?per_page=30&page=1", "GET", None)]
        )

    def test_custom_pagination_endpoint(self):
        gh = self.use(FakeGh(api_result=[]))
        list_discussions(repo="owner/name", per_page=5, page=3)
        self.assertEqual(
            gh.api_calls, [("repos/owner/name/discussions?per_page=5&page=3", "GET", None)]
        )

    def test_none_and_empty_api_response(self):
        gh = self.use(FakeGh(api_result=None))
        self.assertEqual(list_discussions(repo="owner/name"), [])
        gh.api_result = []
        self.assertEqual(list_discussions(repo="owner/name"), [])

    def test_full_record_normalization(self):
        raw = [
            {
                "number": 7,
                "title": "T",
                "html_url": "http://x",
                "state": "open",
                "created_at": "c",
                "updated_at": "u",
                "user": {"login": "alice"},
                "body": "hello",
                "category": {"slug": "ideas", "name": "Ideas"},
                "comments": 3,
            }
        ]
        self.use(FakeGh(api_result=raw))
        result = list_discussions(repo="owner/name")
        self.assertEqual(len(result), 1)
        d = result[0]
        self.assertEqual(d.number, 7)
        self.assertEqual(d.title, "T")
        self.assertEqual(d.html_url, "http://x")
        self.assertEqual(d.state, "open")
        self.assertEqual(d.created_at, "c")
        self.assertEqual(d.updated_at, "u")
        self.assertEqual(d.author, "alice")
        self.assertEqual(d.body, "hello")
        self.assertEqual(d.category, {"slug": "ideas", "name": "Ideas"})
        self.assertEqual(d.comments_count, 3)

    def test_defaults_for_missing_fields(self):
        self.use(FakeGh(api_result=[{}]))
        d = list_discussions(repo="owner/name")[0]
        self.assertIsNone(d.number)
        self.assertIsNone(d.author)
        self.assertIsNone(d.body)
        self.assertEqual(d.title, "")
        self.assertEqual(d.html_url, "")
        self.assertEqual(d.state, "")
        self.assertEqual(d.created_at, "")
        self.assertEqual(d.updated_at, "")
        self.assertEqual(d.category, {})
        self.assertEqual(d.comments_count, 0)

    def test_category_filter_by_slug_and_name(self):
        raw = [
            {"number": 1, "category": {"slug": "ideas", "name": "Ideas"}},
            {"number": 2, "category": {"slug": "other", "name": "Ideas"}},
            {"number": 3, "category": {"slug": "other", "name": "Other"}},
        ]
        self.use(FakeGh(api_result=raw))
        result = list_discussions(repo="owner/name", category="ideas")
        self.assertEqual([d.number for d in result], [1])
        result = list_discussions(repo="owner/name", category="Ideas")
        self.assertEqual([d.number for d in result], [1, 2])

    def test_state_filter_case_insensitive(self):
        raw = [
            {"number": 1, "state": "open"},
            {"number": 2, "state": "OPEN"},
            {"number": 3, "state": "closed"},
        ]
        self.use(FakeGh(api_result=raw))
        result = list_discussions(repo="owner/name", state="open")
        self.assertEqual([d.number for d in result], [1, 2])

    def test_combined_filters(self):
        raw = [
            {"number": 1, "state": "open", "category": {"slug": "ideas"}},
            {"number": 2, "state": "closed", "category": {"slug": "ideas"}},
            {"number": 3, "state": "open", "category": {"slug": "other"}},
        ]
        self.use(FakeGh(api_result=raw))
        result = list_discussions(repo="owner/name", category="ideas", state="OPEN")
        self.assertEqual([d.number for d in result], [1])


class TestGetDiscussion(PatchMixin):
    def test_missing_number_raises(self):
        self.use(FakeGh())
        with self.assertRaises(ValueError):
            get_discussion(repo="owner/name", number=None)

    def test_string_number_converted_to_int(self):
        gh = self.use(FakeGh(discussion={"number": 42}))
        get_discussion(repo="owner/name", number="42")
        self.assertEqual(gh.get_calls, [("owner", "name", 42)])

    def test_normalization(self):
        gh = self.use(
            FakeGh(
                discussion={
                    "number": 9,
                    "title": "T",
                    "html_url": "u",
                    "state": "open",
                    "created_at": "c",
                    "updated_at": "up",
                    "user": {"login": "bob"},
                    "body": "b",
                    "category": {"slug": "ideas"},
                    "comments": 2,
                }
            )
        )
        d = get_discussion(repo="owner/name", number=9)
        self.assertEqual(gh.get_calls, [("owner", "name", 9)])
        self.assertEqual(d.number, 9)
        self.assertEqual(d.author, "bob")
        self.assertEqual(d.category, {"slug": "ideas"})
        self.assertEqual(d.comments_count, 2)


class TestListDiscussionComments(PatchMixin):
    def test_missing_number_raises(self):
        self.use(FakeGh())
        with self.assertRaises(ValueError):
            list_discussion_comments(repo="owner/name", number=None)

    def test_endpoint_with_per_page(self):
        gh = self.use(FakeGh(api_result=[]))
        list_discussion_comments(repo="owner/name", number=5)
        list_discussion_comments(repo="owner/name", number=5, per_page=7)
        self.assertEqual(
            gh.api_calls,
            [
                ("repos/owner/name/discussions/5/comments?per_page=30", "GET", None),
                ("repos/owner/name/discussions/5/comments?per_page=7", "GET", None),
            ],
        )

    def test_author_present_and_absent(self):
        raw = [
            {"id": 1, "body": "a", "created_at": "c", "user": {"login": "alice"}},
            {"id": 2, "body": "b", "created_at": "c"},
        ]
        self.use(FakeGh(api_result=raw))
        comments = list_discussion_comments(repo="owner/name", number=5)
        self.assertEqual(comments[0].author, "alice")
        self.assertIsNone(comments[1].author)

    def test_empty_response(self):
        self.use(FakeGh(api_result=None))
        self.assertEqual(list_discussion_comments(repo="owner/name", number=5), [])


class TestAddDiscussionComment(PatchMixin):
    def test_missing_number_or_body_raises_without_client_call(self):
        gh = self.use(FakeGh())
        for number, body in ((None, "b"), (1, None), (1, "")):
            with self.assertRaises(ValueError):
                add_discussion_comment(repo="owner/name", number=number, body=body)
        self.assertEqual(gh.add_calls, [])

    def test_success_passthrough(self):
        gh = self.use(FakeGh(add_result={"id": 1, "body": "b"}))
        out = add_discussion_comment(repo="owner/name", number=5, body="b")
        self.assertEqual(out, {"id": 1, "body": "b"})
        self.assertEqual(gh.add_calls, [("owner", "name", 5, "b")])

    def test_empty_result_returns_empty_dict(self):
        self.use(FakeGh(add_result=None))
        self.assertEqual(add_discussion_comment(repo="owner/name", number=5, body="b"), {})


class TestListDiscussionCategories(PatchMixin):
    def test_passthrough(self):
        cats = [{"id": "1", "slug": "ideas", "name": "Ideas"}]
        gh = self.use(FakeGh(categories=cats))
        self.assertEqual(list_discussion_categories(repo="owner/name"), cats)
        self.assertEqual(gh.cat_calls, [("owner", "name")])


class TestCreateDiscussion(PatchMixin):
    def test_missing_title_or_body_raises(self):
        self.use(FakeGh())
        with self.assertRaises(ValueError):
            create_discussion(repo="owner/name", category_slug="ideas", title=None, body="b")
        with self.assertRaises(ValueError):
            create_discussion(repo="owner/name", category_slug="ideas", title="t", body=None)

    def test_missing_category_raises(self):
        self.use(FakeGh())
        with self.assertRaises(ValueError):
            create_discussion(repo="owner/name", title="t", body="b")

    def test_category_resolved_by_slug(self):
        gh = self.use(
            FakeGh(categories=[{"id": "C1", "slug": "ideas", "name": "Ideas"}], create_result={"id": "D1"})
        )
        out = create_discussion(repo="owner/name", category_slug="ideas", title="t", body="b")
        self.assertEqual(out, {"id": "D1"})
        self.assertEqual(gh.create_calls, [("owner", "name", "C1", "t", "b")])

    def test_category_resolved_by_name(self):
        gh = self.use(
            FakeGh(categories=[{"id": "C2", "slug": "other", "name": "Ideas"}], create_result={"id": "D2"})
        )
        create_discussion(repo="owner/name", category_slug="Ideas", title="t", body="b")
        self.assertEqual(gh.create_calls, [("owner", "name", "C2", "t", "b")])

    def test_unknown_category_raises(self):
        self.use(FakeGh(categories=[{"id": "C1", "slug": "ideas", "name": "Ideas"}]))
        with self.assertRaises(ValueError):
            create_discussion(repo="owner/name", category_slug="nope", title="t", body="b")

    def test_explicit_category_id_skips_lookup(self):
        gh = self.use(FakeGh(create_result={"id": "D3"}))
        create_discussion(repo="owner/name", category_id="CX", title="t", body="b")
        self.assertEqual(gh.cat_calls, [])
        self.assertEqual(gh.create_calls, [("owner", "name", "CX", "t", "b")])


class TestListOpenIdeas(PatchMixin):
    def test_returns_only_open_ideas(self):
        raw = [
            {"number": 1, "state": "open", "category": {"slug": "ideas"}},
            {"number": 2, "state": "closed", "category": {"slug": "ideas"}},
            {"number": 3, "state": "open", "category": {"slug": "other"}},
        ]
        gh = self.use(FakeGh(api_result=raw))
        result = list_open_ideas(repo="owner/name")
        self.assertEqual([d.number for d in result], [1])
        self.assertEqual(
            gh.api_calls, [("repos/owner/name/discussions?per_page=30&page=1", "GET", None)]
        )


class TestResolveRepo(PatchMixin):
    def test_repo_none_uses_resolve_repo(self):
        self.use(FakeGh(api_result=[]))
        list_discussions(repo=None)
        self.assertEqual(self.resolve_calls, [None])

    def test_repo_passthrough_to_resolve_repo(self):
        self.use(FakeGh(api_result=[]))
        list_discussions(repo="explicit/repo")
        self.assertEqual(self.resolve_calls, ["explicit/repo"])


if __name__ == "__main__":
    unittest.main()
