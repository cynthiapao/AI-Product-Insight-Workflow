import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


class RenderTriggerTests(unittest.TestCase):
    def test_actual_resolver_handles_multiple_commits_and_waits_for_screenshots(self):
        workflow = (Path(__file__).resolve().parents[1] / '.github/workflows/render-social-assets.yml').read_text()
        block = workflow.split('      - name: Resolve article slug\n', 1)[1].split('      - uses:', 1)[0]
        script = textwrap.dedent(block.split('        run: |\n', 1)[1])
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            def git(*args):
                return subprocess.check_output(['git', '-C', temp, *args], text=True).strip()

            git('init', '-q')
            assets = root / 'inputs/assets/rootly'
            assets.mkdir(parents=True)
            bundle = root / 'output/social/rootly/social.json'
            bundle.parent.mkdir(parents=True)
            bundle.write_text(json.dumps({'screenshots': [
                {'filename': 'one.png', 'required': True},
                {'filename': 'two.png', 'required': True},
            ]}))
            (assets / 'README.md').write_text('Instructions')
            def commit(message):
                git('add', '.')
                git('-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', message)
                return git('rev-parse', 'HEAD')

            base = commit('base')
            (assets / 'README.md').write_text('Updated instructions')
            commit('edit instructions')
            (root / 'article.md').write_text('New article text')
            latest = commit('edit content')
            output = root / 'output.txt'
            def resolve(before, head, manual=''):
                if output.exists():
                    output.unlink()
                env = dict(os.environ, BEFORE_SHA=before, GITHUB_SHA=head,
                           GITHUB_OUTPUT=str(output), MANUAL_SLUG=manual)
                result = subprocess.run(['bash', '-eo', 'pipefail', '-c', script], cwd=root,
                                        env=env, capture_output=True, text=True, check=True)
                return result.stdout, output.read_text() if output.exists() else ''

            message, value = resolve(base, latest)
            self.assertIn('没有新增或修改截图', message)
            self.assertEqual(value, '')
            (assets / 'one.png').write_bytes(b'first screenshot placeholder')
            first = commit('first screenshot')
            message, value = resolve(latest, first)
            self.assertIn('two.png', message)
            self.assertEqual(value, '')
            (assets / 'two.png').write_bytes(b'second screenshot placeholder')
            second = commit('second screenshot')
            self.assertEqual(resolve(latest, second)[1], 'slug=rootly\n')
            self.assertEqual(resolve('0' * 40, second)[1], 'slug=rootly\n')
            self.assertEqual(resolve('', second, 'rootly')[1], 'slug=rootly\n')
            (assets / 'one.png').unlink()
            deleted = commit('remove screenshot')
            self.assertEqual(resolve(second, deleted)[1], '')
