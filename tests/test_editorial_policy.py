import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from ai_product_insight.agents import ResearchAgent, ScoutAgent
from ai_product_insight.config import SourceConfig, WorkflowConfig
from ai_product_insight.discovery import deduplicate
from ai_product_insight.history import filter_history, load_history, product_key, record_coverage
from ai_product_insight.models import EvidenceItem, EvidenceQuality, ProductCandidate
from ai_product_insight.sources import fetch_product_updates, fetch_product_feed, FetchError
from tests.test_scout_response import FixedScoutLLM


NOW = datetime.now(timezone.utc)


def candidate(name='Known App', segment='established', update='new-workspace'):
    return ProductCandidate(name=name, url=f'https://{name.lower().replace(" ", "")}.example/',
                            source='test', market_segment=segment,
                            announcement_url=f'https://vendor.example/{update}' if name == 'Known App' else f'https://vendor.example/{name.replace(" ", "-")}/{update}')


def record(c, age=1, run='one'):
    return dict(run_id=run, product_key=product_key(c), topic_key=str(c.announcement_url or c.url),
                segment=c.market_segment, generated_at=(NOW-timedelta(days=age)).isoformat())


class HistoryPolicyTests(unittest.TestCase):
    def filter(self, candidates, records):
        return filter_history(candidates, records, cooldown_days=56, emerging_window=4, now=NOW)

    def test_same_topic_stays_blocked_after_product_cooldown(self):
        c = candidate()
        accepted, excluded = self.filter([c], [record(c, age=90)])
        self.assertEqual(accepted, [])
        self.assertEqual(excluded[0]['reason'], 'topic_already_covered')

    def test_new_update_of_same_product_blocked_for_eight_weeks(self):
        old, new = candidate(update='old'), candidate(update='new')
        accepted, excluded = self.filter([new], [record(old)])
        self.assertEqual(accepted, [])
        self.assertEqual(excluded[0]['reason'], 'product_cooldown')
        self.assertEqual(self.filter([new], [record(old, age=57)])[0], [new])

    def test_emerging_requires_three_established_articles(self):
        new = candidate('New App', 'emerging')
        established = [record(candidate(f'App {i}'), run=str(i)) for i in range(3)]
        self.assertEqual(self.filter([new], established[:2])[0], [])
        self.assertEqual(self.filter([new], established)[0], [new])
        self.assertEqual(self.filter([new], established + [record(candidate('Other', 'emerging'), run='x')])[0], [])

    def test_established_first_even_when_emerging_is_eligible(self):
        history = [record(candidate(f'App {i}'), run=str(i)) for i in range(3)]
        known, new = candidate(), candidate('New', 'emerging')
        self.assertEqual(self.filter([new, known], history)[0], [known, new])

    def test_domain_normalization_and_distinct_hosted_projects(self):
        a = ProductCandidate(name='A', url='https://www.app.example/new', source='test')
        b = ProductCandidate(name='B', url='https://app.example/old', source='test')
        self.assertEqual(product_key(a), product_key(b))
        a.url = 'https://github.com/owner/a'
        b.url = 'https://github.com/owner/b'
        self.assertNotEqual(product_key(a), product_key(b))

    def test_reads_unmerged_branch_and_deduplicates_inherited_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                return subprocess.check_output(['git', '-C', tmp, *args], text=True).strip()
            git('init', '-q')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'main')
            base = git('rev-parse', 'HEAD')
            c = candidate()
            record_coverage(root, c, 'week1', generated_at=NOW.isoformat())
            git('add', '.')
            git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'draft')
            git('update-ref', 'refs/remotes/origin/insight-draft/1', 'HEAD')
            git('update-ref', 'refs/remotes/origin/insight-draft/2', 'HEAD')
            # Leave the draft ledger exclusively on the remote-tracking refs.
            git('checkout', '-q', base)
            self.assertFalse((root/'data/topic-history/week1.json').exists())
            history = load_history(root, root/'data/runs')
            self.assertEqual(len(history), 1)
            self.assertEqual(self.filter([c], history)[0], [])

    def test_bootstraps_legacy_success_not_merely_selected_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root/'data/runs/legacy'
            run.mkdir(parents=True)
            c, rejected = candidate(), candidate('Rejected')
            (run/'run-report.json').write_text(json.dumps(dict(run_id='legacy', mode='scheduled',
                status='partial', finished_at=NOW.isoformat(), outputs=['article.md'], errors=[])))
            for i, item, quality in [(1,rejected,'insufficient'), (2,c,'usable')]:
                (run/f'03-research-{i}.json').write_text(json.dumps(dict(candidate=item.model_dump(mode='json'), quality=quality)))
            history = load_history(root, root/'data/runs')
            self.assertEqual([r['product_key'] for r in history], [product_key(c)])

    def test_invalid_history_is_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root/'data/topic-history/broken.json'
            p.parent.mkdir(parents=True)
            p.write_text('{broken')
            with self.assertRaises(ValueError):
                load_history(root, root/'data/runs')


class ProductSourceTests(unittest.TestCase):
    def source(self, kind='product_updates'):
        return SourceConfig(name='Updates', kind=kind, url='https://hn.algolia.com/api/v1/search_by_date',
            products=[dict(name='Known App', url='https://knownapp.example/', official_domains=['vendor.example'])],
            min_comments=10, min_points=20, limit=10)

    def test_updates_keep_official_identity_date_and_discussion(self):
        calls = []
        class Fetcher:
            def fetch_json(self, url):
                calls.append(url)
                common = dict(created_at_i=int(NOW.timestamp()), num_comments=15, points=40)
                return {'hits':[
                    dict(common, objectID='1', title='Known App launches team workspace', url='https://vendor.example/news/workspace'),
                    dict(common, objectID='2', title='Known App unofficial clone', url='https://vendor.example.attacker.example/fake'),
                    dict(common, objectID='3', title='Unrelated model launch', url='https://vendor.example/model'),
                    dict(common, objectID='4', title='Known App old news', url='https://vendor.example/old', created_at_i=1),
                    dict(common, objectID='5', title='Known App no traction', url='https://vendor.example/small', num_comments=1),
                ]}
        result = fetch_product_updates(self.source(), Fetcher())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].market_segment, 'established')
        self.assertEqual(str(result[0].url), 'https://knownapp.example/')
        self.assertEqual(str(result[0].announcement_url), 'https://vendor.example/news/workspace')
        self.assertEqual(result[0].hn_story_id, 1)
        params = parse_qs(urlsplit(calls[0]).query)
        self.assertEqual(params['tags'], ['story'])
        self.assertIn('points>=20', params['numericFilters'][0])

    def test_official_feed_rejects_old_undated_and_unrelated_announcements(self):
        xml = '<rss><channel>'
        for title, date in [('Known App workspace', NOW.isoformat()), ('Known App old', '2000-01-01T00:00:00Z'),
                            ('Known App undated', ''), ('Model weights released', NOW.isoformat())]:
            xml += f'<item><title>{title}</title><link>https://vendor.example/news/{title.replace(" ", "-")}</link><pubDate>{date}</pubDate></item>'
        xml += '</channel></rss>'
        class Fetcher:
            def fetch_text(self, url): return xml
        result = fetch_product_feed(self.source('product_feed'), Fetcher())
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].name, 'Known App')

    def test_different_updates_of_same_app_keep_distinct_ids(self):
        a, b = candidate(update='one'), candidate(update='two')
        self.assertNotEqual(a.candidate_id, b.candidate_id)
        self.assertEqual(len(deduplicate([a,b])), 2)
        self.assertEqual(len(deduplicate([a,a])), 1)

    def test_all_search_failures_surface(self):
        class Fetcher:
            def fetch_json(self, url): raise FetchError('offline')
        with self.assertRaises(FetchError):
            fetch_product_updates(self.source(), Fetcher())


class AdoptionEvidenceTests(unittest.TestCase):
    def research(self, adoption, updates, segment='established', strict=True):
        c = candidate(segment=segment)
        evidence = [EvidenceItem(title='Release', url=c.announcement_url, source_type='release',
                                excerpt='Known App adds workspace approvals to its existing collaboration flow.'),
                    EvidenceItem(title='Usage', url='https://news.ycombinator.com/item?id=1', source_type='community',
                                excerpt='Our design team has used this app daily for six months to review customer work.')]
        class LLM:
            def generate_json(self, system, user):
                return dict(verified_facts=[], open_questions=[], quality='usable',
                            adoption_evidence_urls=adoption, update_evidence_urls=updates)
        config = WorkflowConfig(sources=[], min_evidence_items=2, prefer_adopted_apps=strict)
        return ResearchAgent(LLM(), None, config).research(c, seed_evidence=evidence, require_evidence_mix=True)

    def test_real_independent_usage_and_official_update_pass(self):
        result = self.research(['https://news.ycombinator.com/item?id=1'], ['https://vendor.example/new-workspace'])
        self.assertEqual(result.quality, EvidenceQuality.usable)

    def test_known_brand_without_usage_proof_fails(self):
        self.assertEqual(self.research([], ['https://vendor.example/new-workspace']).quality, EvidenceQuality.insufficient)

    def test_established_update_rechecks_specific_firsthand_usage(self):
        c = candidate()
        quote = "I tried creating a Today's Tasks list from my projects, but the process was clunky."
        release = EvidenceItem(title='Release', url=c.announcement_url, source_type='release',
                               excerpt='Known App now builds custom widgets from its existing workspace.')
        community = EvidenceItem(title='Discussion', url='https://news.ycombinator.com/item?id=1',
                                 source_type='community', excerpt='Some speculation about adoption. ' + quote)
        initial = dict(quality='insufficient', verified_facts=['A user tried the widget for a task list.'],
                       adoption_evidence_urls=[], update_evidence_urls=[str(release.url)],
                       open_questions=['No evidence of widespread adoption.'])
        config = WorkflowConfig(sources=[], prefer_adopted_apps=True)
        for citation, excerpt, expected in [
            (str(community.url), quote, EvidenceQuality.usable),
            (str(community.url), 'Invented quotation claiming many users.', EvidenceQuality.insufficient),
            (str(release.url), release.excerpt, EvidenceQuality.insufficient),
            (str(community.url), '', EvidenceQuality.insufficient),
        ]:
            with self.subTest(citation=citation, excerpt=excerpt):
                class LLM:
                    calls = 0
                    def generate_json(self, system, user):
                        self.calls += 1
                        if '[USAGE_RECHECK]' in system:
                            return dict(initial, quality='usable', adoption_evidence_urls=[citation],
                                        adoption_quote=excerpt)
                        return initial.copy()
                llm = LLM()
                result = ResearchAgent(llm, None, config).research(
                    c, seed_evidence=[release, community], require_evidence_mix=True)
                self.assertEqual(result.quality, expected)
                self.assertEqual(llm.calls, 2)

    def test_model_cannot_cite_nonexistent_or_promotional_adoption(self):
        for citation in ['https://invented.example/proof', 'https://vendor.example/new-workspace']:
            self.assertEqual(self.research([citation], ['https://vendor.example/new-workspace']).quality, EvidenceQuality.insufficient)

    def test_established_app_needs_a_material_update(self):
        self.assertEqual(self.research(['https://news.ycombinator.com/item?id=1'], []).quality, EvidenceQuality.insufficient)

    def test_emerging_still_needs_usage_but_not_established_release(self):
        self.assertEqual(self.research(['https://news.ycombinator.com/item?id=1'], [], 'emerging').quality, EvidenceQuality.usable)
        self.assertEqual(self.research([], [], 'emerging').quality, EvidenceQuality.insufficient)

    def test_manual_legacy_policy_keeps_existing_evidence_behavior(self):
        self.assertEqual(self.research([], [], strict=False).quality, EvidenceQuality.usable)

    def test_scout_puts_established_before_model_preferred_new_product(self):
        config = WorkflowConfig(sources=[], prefer_adopted_apps=True)
        new, known = candidate('New', 'emerging'), candidate()
        self.assertEqual(ScoutAgent(FixedScoutLLM(), config).select([new, known]), [known, new])

    def test_empty_selection_is_valid(self):
        class LLM:
            def generate_json(self, system, user): return {'assessments': [], 'selected_ids': []}
        self.assertEqual(ScoutAgent(LLM(), WorkflowConfig(sources=[])).select([candidate()]), [])

class PolicyPipelineIntegrationTests(unittest.TestCase):
    def test_second_scheduled_run_skips_product_while_manual_still_works(self):
        from ai_product_insight.agents import AgentCrew, EditorAgent, InsightAgent
        from ai_product_insight.discovery import DiscoveryAgent
        from ai_product_insight.llm import OfflineDemoLLM
        from ai_product_insight.models import ResearchPack
        from ai_product_insight.pipeline import InsightPipeline
        researched = []
        class Researcher:
            def research(self, c, **kwargs):
                researched.append(c.name)
                evidence = EvidenceItem(title='Official usage', url=c.url, source_type='official',
                    excerpt='Users can review staged work and intervene before the final result is generated.')
                return ResearchPack(candidate=c, evidence=[evidence], quality='usable')
        config = WorkflowConfig(sources=[], prefer_adopted_apps=True)
        llm = OfflineDemoLLM()
        crew = AgentCrew(scout=ScoutAgent(llm, config), researcher=Researcher(),
                         analyst=InsightAgent(llm), editor=EditorAgent(llm))
        c = candidate()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = InsightPipeline(DiscoveryAgent(config, None), crew, root/'output/drafts', root/'data/runs')
            first = pipeline.run('scheduled', fixture_candidates=[c])
            self.assertEqual(first.status, 'completed')
            self.assertTrue(first.outputs)
            self.assertEqual(len(list((root/'data/topic-history').glob('*.json'))), 1)
            second = pipeline.run('scheduled', fixture_candidates=[c])
            self.assertEqual(second.outputs, [])
            self.assertEqual(researched, [c.name])
            excluded = json.loads((root/'data/runs'/second.run_id/'00-history-exclusions.json').read_text())
            self.assertEqual(excluded[0]['reason'], 'topic_already_covered')
            manual = pipeline.run('manual', fixture_candidates=[c])
            self.assertTrue(manual.outputs)
            self.assertEqual(researched, [c.name, c.name])

    def test_release_on_parent_company_domain_is_collected_with_original_discussion(self):
        from ai_product_insight.research import collect_research_evidence
        from ai_product_insight.sources import FetchedPage
        c = candidate().model_copy(update={'official_domains':['vendor.example'], 'hn_story_id':123})
        class Fetcher:
            def fetch_page(self, url):
                if url == str(c.announcement_url):
                    return FetchedPage(url, '<title>Known App workspace</title><p>Known App adds workspace approvals and review controls for teams using its existing collaboration app.</p>')
                raise FetchError('app requires login')
            def fetch_json(self, url):
                return dict(url=str(c.announcement_url), title='Known App adds team workspace', author='vendor',
                    children=[dict(author='real-user', text='Our team uses Known App daily to review customer work, and the new approval controls solve our review bottleneck.')])
        result = collect_research_evidence(c, Fetcher())
        self.assertEqual([e.source_type for e in result.items], ['release', 'community'])
        self.assertEqual(str(result.items[0].url), str(c.announcement_url))

class CurrentUpdateCitationTests(unittest.TestCase):
    def test_rss_update_searches_for_exact_announcement_url(self):
        from ai_product_insight.research import collect_research_evidence
        from ai_product_insight.sources import FetchedPage
        c = candidate().model_copy(update={'official_domains':['vendor.example']})
        announce = str(c.announcement_url)
        class Fetcher:
            def fetch_page(self, url):
                if url == announce:
                    return FetchedPage(url, '<title>Known App update</title><p>Known App adds workspace approvals and review controls for teams in its collaboration app.</p>')
                raise FetchError('app requires login')
            def fetch_json(self, url):
                if '/search?' in url:
                    query = parse_qs(urlsplit(url).query)
                    if query.get('restrictSearchableAttributes') == ['url'] and query['query'] == [announce]:
                        return {'hits': [{'objectID':'123', 'url':announce, 'title':'Known App update'}]}
                    return {'hits': []}
                return {'url':announce, 'title':'Known App update', 'author':'vendor',
                        'children':[{'author':'user', 'text':'I use Known App every day for review and tried the new workspace controls with my team.'}]}
        result = collect_research_evidence(c, Fetcher())
        self.assertEqual([e.source_type for e in result.items], ['release', 'community'])

    def test_rss_dedup_retains_exact_hn_discussion(self):
        rss = candidate()
        hn = candidate().model_copy(update={'hn_story_id':123, 'discussion_comments':40})
        result = deduplicate([rss, hn])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].hn_story_id, 123)
        self.assertEqual(result[0].discussion_comments, 40)

    def test_generic_homepage_cannot_replace_current_release_evidence(self):
        c = candidate()
        evidence = [EvidenceItem(title='Homepage', url=c.url, source_type='official',
                                 excerpt='Known App is a collaborative app with familiar productivity features.'),
                    EvidenceItem(title='Use', url='https://news.ycombinator.com/item?id=1', source_type='community',
                                 excerpt='Our team uses the app every day to review work and support customers.')]
        class LLM:
            def generate_json(self, system, user):
                return dict(quality='usable', adoption_evidence_urls=[str(evidence[1].url)],
                            update_evidence_urls=[str(c.url)])
        result = ResearchAgent(LLM(), None, WorkflowConfig(sources=[], prefer_adopted_apps=True)).research(
            c, seed_evidence=evidence, require_evidence_mix=True)
        self.assertEqual(result.quality, EvidenceQuality.insufficient)

class ScoutAbstentionTests(unittest.TestCase):
    def test_editor_can_abstain_even_when_dimension_scores_exceed_threshold(self):
        class LLM(FixedScoutLLM):
            def generate_json(self, system, user):
                result = super().generate_json(system, user)
                result['selected_ids'] = []
                return result
        self.assertEqual(ScoutAgent(LLM(), WorkflowConfig(sources=[])).select([candidate()]), [])
