import json
import tempfile
import unittest
from pathlib import Path

from ai_product_insight.agents import EditorAgent, InsightAgent, SocialRepurposeAgent
from ai_product_insight.llm import OfflineDemoLLM
from ai_product_insight.quality_review import QualityReviewer, EditorialReviewError
from tests.test_editorial_context import research_pack


class RevisionLLM:
    def __init__(self, issue, replacement=None):
        self.issue = issue
        self.replacement = replacement
        self.calls = []

    def generate_json(self, system, user):
        data = json.loads(user)
        self.calls.append(data)
        if '[QUALITY_REVIEW]' in system:
            draft = data['draft']
            return {'issues': [self.issue] if self.replacement is None or '持续喂养的活体' in draft.get('opening', '') else []}
        return {**data['draft'], 'opening': self.replacement or data['draft']['opening']}


class QualityReviewTests(unittest.TestCase):
    def setUp(self):
        self.research = research_pack()
        llm = OfflineDemoLLM()
        self.insight = InsightAgent(llm).analyze(self.research)
        self.article = EditorAgent(llm).draft(self.research, self.insight)
        self.issue = dict(category='language', location='opening', problem='生硬比喻', correction='用自然中文描述任务')

    def test_revised_article_is_reaudited_and_metadata_remains_intact(self):
        self.article.opening += '持续喂养的活体。'
        new_opening = '用户可以直接查看任务执行过程，并根据阶段结果调整需求。实际节省的时间仍需要通过使用验证。'
        llm = RevisionLLM(self.issue, new_opening)
        with tempfile.TemporaryDirectory() as temp:
            checkpoint = Path(temp)/'review.json'
            result = QualityReviewer(llm).article(self.article, self.insight, [self.research], checkpoint)
            self.assertEqual(result.opening, new_opening)
            self.assertEqual(result.sources, self.article.sources)
            self.assertEqual(result.slug, self.article.slug)
            self.assertEqual(result.review_status, 'draft')
            self.assertEqual(len(llm.calls), 3)
            self.assertEqual(llm.calls[0]['evidence'][0]['url'], str(self.research.evidence[0].url))
            self.assertEqual(json.loads(checkpoint.read_text())[-1]['issues'], [])

    def test_unresolved_review_is_bounded_and_rejected(self):
        llm = RevisionLLM(self.issue)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'review.json'
            with self.assertRaises(EditorialReviewError):
                QualityReviewer(llm).article(self.article, self.insight, [self.research], path)
            self.assertEqual(len(llm.calls), 5)
            self.assertEqual(len(json.loads(path.read_text())), 3)

    def test_social_review_cannot_change_screenshot_identity(self):
        bundle = SocialRepurposeAgent(OfflineDemoLLM()).draft(self.article)
        class Model:
            def generate_json(self, system, user):
                if '[QUALITY_REVIEW]' in system:
                    return {'issues': [dict(category='facts', location='carousel', problem='截图说明', correction='限定说明')]}
                draft = json.loads(user)['draft']
                draft['screenshots'][0]['filename'] = 'different.png'
                return draft
        self.assertTrue(bundle.screenshots)
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(EditorialReviewError, '截图文件身份'):
                QualityReviewer(Model()).social(bundle, self.article, Path(temp)/'review.json')
