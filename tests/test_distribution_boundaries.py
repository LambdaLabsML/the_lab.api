"""Build synthetic distributions so local project artifacts cannot be shipped."""
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
import zipfile


class DistributionBoundaryTests(unittest.TestCase):
    def test_fresh_sdist_and_wheels_exclude_project_artifacts(self):
        build_python = None
        for candidate in dict.fromkeys([sys.executable, shutil.which('python3'), shutil.which('python')]):
            if candidate and subprocess.run([candidate, '-c', 'import setuptools, wheel'],
                                             capture_output=True).returncode == 0:
                build_python = candidate
                break
        if build_python is None:
            self.skipTest('Distribution checks require setuptools and wheel')
        repository = Path(__file__).parents[1]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'source'
            source.mkdir()
            for filename in ('pyproject.toml', 'MANIFEST.in'):
                shutil.copyfile(repository / filename, source / filename)
            files = {
                'the_lab/__init__.py': '',
                'the_lab/cli.py': 'def main(): pass\n',
                'the_lab/public_demo.html': '<h1>Public distribution fixture</h1>',
                'the_lab/agent_skills/skills/distribution_fixture.py': 'PUBLIC_SKILL = True\n',
                'the_lab/static/index.html': '<h1>Dashboard fixture</h1>',
                'the_lab/static/assets/distribution_fixture.js': 'window.fixture = true;\n',
                'the_lab/artifacts/private_fixture.json': '{"private_fixture": true}',
                'the_lab/artifacts/private_fixture.py': 'PRIVATE_FIXTURE = True\n',
                'the_lab/artifacts/nested/__init__.py': 'PRIVATE_FIXTURE = True\n',
                'the_lab/artifacts/nested/private_fixture.json': '{"private_fixture": true}',
                'the_lab/artifacts/namespace/private_fixture.py': 'PRIVATE_FIXTURE = True\n',
            }
            for filename, content in files.items():
                target = source / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
            script = ('from setuptools.build_meta import build_sdist, build_wheel; '
                      'build_sdist("dist"); build_wheel("dist")')
            result = subprocess.run([build_python, '-c', script], cwd=source,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            source_archive = next((source / 'dist').glob('*.tar.gz'))
            with tarfile.open(source_archive) as archive:
                entries = archive.getnames()
                self.assertFalse(any('/the_lab/artifacts/' in name for name in entries), entries)
                for name in ('public_demo.html', 'agent_skills/skills/distribution_fixture.py',
                             'static/index.html', 'static/assets/distribution_fixture.js'):
                    self.assertTrue(any(entry.endswith('/the_lab/' + name) for entry in entries), name)
                # This archive contains only synthetic fixture files and known
                # setuptools metadata; materialize its regular files explicitly.
                extracted = root / 'from-sdist'
                for member in archive.getmembers():
                    if member.isfile():
                        relative = Path(*Path(member.name).parts[1:])
                        self.assertNotIn('..', relative.parts)
                        destination = extracted / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(archive.extractfile(member).read())
            rebuilt = subprocess.run([build_python, '-c',
                                      'from setuptools.build_meta import build_wheel; build_wheel("dist")'],
                                     cwd=extracted, capture_output=True, text=True, timeout=60)
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stdout + rebuilt.stderr)
            for wheel in (next((source / 'dist').glob('*.whl')), next((extracted / 'dist').glob('*.whl'))):
                with zipfile.ZipFile(wheel) as archive:
                    entries = archive.namelist()
                    self.assertFalse(any(name.startswith('the_lab/artifacts/') for name in entries), entries)
                    self.assertFalse(any(b'PRIVATE_FIXTURE' in archive.read(name) for name in entries))
                    for name in ('public_demo.html', 'agent_skills/skills/distribution_fixture.py',
                                 'static/index.html', 'static/assets/distribution_fixture.js'):
                        self.assertIn('the_lab/' + name, entries)
