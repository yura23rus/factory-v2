import unittest
from unittest.mock import patch

from ops import promote_dev as release


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(release, "print", create=True))

    @patch.object(release, "api")
    def test_failed_or_skipped_suite_never_qualifies(self, api):
        run = dict(path=release.WORKFLOW, head_sha="dev", event="push", head_branch=release.DEV,
                   head_repository=dict(full_name=release.REPO), status="completed",
                   id=123, html_url="run", conclusion="failure")
        api.return_value = {"workflow_runs": [run]}
        with self.assertRaisesRegex(RuntimeError, "failed"):
            release.checks("dev")
        run["conclusion"] = "success"
        api.side_effect = [api.return_value, {"jobs": [{"name": "synthetic", "conclusion": "skipped"}]}]
        with self.assertRaisesRegex(RuntimeError, "No successful"):
            release.checks("dev")

    def pr(self):
        return dict(state="open", number=5, draft=False, mergeable=True, mergeable_state="clean",
                    head=dict(repo=dict(full_name=release.REPO), ref=release.DEV, sha="dev"),
                    base=dict(repo=dict(full_name=release.REPO), ref="main", sha="base"))

    @patch.object(release, "ref", side_effect=["dev", "base", "base"])
    @patch.object(release, "api")
    def test_create_and_merge_only_tested_sha(self, api, ref):
        api.side_effect = [[], self.pr(), self.pr(), dict(merged=True, sha="merge"), dict(tree=dict(sha="tree"))]
        release.promote("dev", "base", "tree", "run")
        self.assertEqual(api.call_args_list[1].args, ("pulls", "POST"))
        self.assertEqual(api.call_args_list[3].kwargs, dict(sha="dev", merge_method="merge"))

    @patch.object(release, "ref", side_effect=["dev", "base"])
    @patch.object(release, "api")
    def test_existing_pr_moved(self, api, ref):
        changed = self.pr()
        changed["head"]["sha"] = "other"
        api.side_effect = [[self.pr()], changed]
        with self.assertRaisesRegex(RuntimeError, "revision"):
            release.promote("dev", "base", "tree", "run")
        self.assertTrue(all(len(call.args) == 1 for call in api.call_args_list))
