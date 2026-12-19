import json
import unittest
from ai_product_insight.agents import InsightAgent, EditorAgent, SocialRepurposeAgent
from ai_product_insight.llm import OfflineDemoLLM
from ai_product_insight.models import EditorialAngle
from tests.test_editorial_context import research_pack


class RecordingLLM(OfflineDemoLLM):
    def __init__(self): self.calls=[]
    def generate_json(self,system,user):
        self.calls.append((system,json.loads(user)))
        return super().generate_json(system,user)


class EditorialAngleTests(unittest.TestCase):
    def test_author_notes_and_primary_angle_reach_all_writing_stages(self):
        research=research_pack()
        research.candidate.manual=True
        research.candidate.author_notes='进入实体行业后更关心故障成本，主线是既有协作习惯，其次经验复用。没有亲测。'
        research.candidate.summary='产品公开摘要，不是作者经历。'
        llm=RecordingLLM()
        insight=InsightAgent(llm).analyze(research)
        article=EditorAgent(llm).draft(research,insight)
        SocialRepurposeAgent(llm).draft(article)
        self.assertEqual(len(llm.calls),4)
        angle,analysis,editor,social=[payload for _,payload in llm.calls]
        self.assertEqual(angle['author_notes'],research.candidate.author_notes)
        self.assertEqual(analysis['editorial_angle'],insight.editorial_angle.model_dump(mode='json'))
        self.assertEqual(editor['insight']['editorial_angle']['primary_mechanism'],insight.editorial_angle.primary_mechanism)
        self.assertEqual(editor['evidence'][0]['url'],str(research.evidence[0].url))
        self.assertEqual(social['article']['author_notes'],research.candidate.author_notes)
        self.assertEqual(article.review_status,'draft')

    def test_automatic_feed_summary_does_not_become_personal_background(self):
        research=research_pack();research.candidate.summary='I used this app, says its vendor.'
        llm=RecordingLLM();InsightAgent(llm).analyze(research)
        self.assertEqual(llm.calls[0][1]['author_notes'],'')

    def test_legacy_manual_notes_are_preserved(self):
        research=research_pack();research.candidate.manual=True;research.candidate.summary='作者提供的旧版关注点。'
        llm=RecordingLLM();InsightAgent(llm).analyze(research)
        self.assertEqual(llm.calls[0][1]['author_notes'],research.candidate.summary)

    def test_rejects_invented_angle_citations(self):
        class LLM(RecordingLLM):
            def generate_json(self,system,user):
                result=super().generate_json(system,user)
                if '[ANGLE]' in system:result['evidence_urls']=['https://invented.example/proof']
                return result
        llm=LLM()
        with self.assertRaisesRegex(ValueError,'实质证据'): InsightAgent(llm).analyze(research_pack())
        self.assertEqual(len(llm.calls),1)

    def test_feed_only_cannot_support_an_editorial_angle(self):
        research=research_pack();research.evidence[0].source_type='feed'
        with self.assertRaisesRegex(ValueError,'实质证据'): InsightAgent(RecordingLLM()).analyze(research)

class ResearchFocusTests(unittest.TestCase):
    def test_collection_reserves_room_for_product_docs_and_release(self):
        from ai_product_insight.research import _parse_page,_diverse_official_links
        parser=_parse_page('<a href="/changelog">Changelog</a><a href="/changelog/new">New release</a>'
            '<a href="/agents">Agents</a><a href="/docs/workflow">Workflow docs</a>')
        urls=_diverse_official_links(parser,'https://example.com/',limit=3)
        self.assertIn('https://example.com/agents',urls)
        self.assertIn('https://example.com/docs/workflow',urls)
        self.assertTrue(any('/changelog' in url for url in urls))

    def test_main_body_is_not_displaced_by_navigation(self):
        from ai_product_insight.research import _evidence_from_html
        html='<nav><p>'+('Marketing navigation copied across every page. '*200)+'</p></nav>'
        html+='<main><p>Specific product mechanism and real workflow details belong in the article evidence.</p></main>'
        item=_evidence_from_html('Demo','https://example.com/',html,'official')
        self.assertIn('Specific product mechanism',item.excerpt)
        self.assertNotIn('Marketing navigation',item.excerpt)
