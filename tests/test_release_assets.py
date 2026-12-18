import io
import json
from pathlib import Path
import re
import unittest
from contextlib import redirect_stdout
from unittest.mock import mock_open, patch


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/update-firmwares.yml'


class ReleaseAssetsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = WORKFLOW.read_text(encoding='utf-8')
        match = re.search(r'mapfile -t ASSETS < <\(python -c "([^"\n]+)"\)', workflow)
        if match is None:
            raise AssertionError('Release asset Python command not found in workflow')
        cls.asset_code = compile(match.group(1), str(WORKFLOW), 'exec')

    def assets(self, manifest):
        output = io.StringIO()
        with patch('builtins.open', mock_open(read_data=json.dumps(manifest))):
            with redirect_stdout(output):
                exec(self.asset_code, {})
        return output.getvalue().splitlines()

    def test_shared_docs_and_distinct_assets_have_deterministic_paths(self):
        entries = [
            {'archive': 'b/archives/B.zip', 'doc': 'b/docs/shared.pdf'},
            {'archive': 'a/archives/A.zip', 'doc': 'a/docs/shared.pdf'},
            {'archive': 'c/archives/C.zip', 'doc': 'c/docs/unique.pdf'},
        ]
        expected = [
            'firmwares/a/archives/A.zip',
            'firmwares/b/archives/B.zip',
            'firmwares/b/docs/shared.pdf',
            'firmwares/c/archives/C.zip',
            'firmwares/c/docs/unique.pdf',
        ]
        for ordered in (entries, list(reversed(entries))):
            with self.subTest(entries=ordered):
                self.assertEqual(self.assets({'firmwares': ordered}), expected)

    def test_missing_empty_and_null_docs(self):
        for fields in ({}, {'doc': ''}, {'doc': None}):
            with self.subTest(fields=fields):
                manifest = {'firmwares': [{'archive': 'a/archives/A.zip', **fields}]}
                self.assertEqual(self.assets(manifest), ['firmwares/a/archives/A.zip'])

    def test_current_manifest_preserves_each_basename_once_and_paths_exist(self):
        manifest = json.loads((ROOT / 'firmwares/manifest.json').read_text(encoding='utf-8'))
        referenced = {'firmwares/' + entry['archive'] for entry in manifest['firmwares']}
        referenced |= {
            'firmwares/' + entry['doc']
            for entry in manifest['firmwares'] if entry.get('doc')
        }
        selected = self.assets(manifest)
        self.assertCountEqual(
            [Path(path).name for path in selected],
            {Path(path).name for path in referenced},
        )
        self.assertEqual(selected, sorted(selected))
        for path in selected:
            with self.subTest(path=path):
                self.assertIn(path, referenced)
                self.assertTrue((ROOT / path).is_file(), path)

        documents = {}
        for entry in manifest['firmwares']:
            if not entry.get('doc'):
                continue
            document = ROOT / 'firmwares' / entry['doc']
            previous = documents.setdefault(document.name, document)
            if document != previous:
                with self.subTest(document=entry['doc']):
                    self.assertEqual(document.read_bytes(), previous.read_bytes())


if __name__ == '__main__':
    unittest.main()
