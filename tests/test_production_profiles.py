"""Production recipes and installed tests must resolve from Eternal alone."""

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'profiles'


class ProductionProfiles(unittest.TestCase):
    def test_recipes_use_production_profiles(self):
        for recipe in sorted((ROOT / 'packages').glob('*/package.yaml')):
            with self.subTest(recipe=recipe.parent.name):
                data = yaml.safe_load(recipe.read_text())
                path = (recipe.parent / data['build']['root']['profile']).resolve()
                expected = 'compiler-policy' if recipe.parent.name == 'openssf-compiler-options' else 'native'
                self.assertEqual(path, PROFILES / f'{expected}.profile.yaml')

    def test_only_eternal_supplies_build_and_acceptance_roots(self):
        for name in ('native', 'compiler-policy', 'eternal'):
            with self.subTest(profile=name):
                profile = yaml.safe_load((PROFILES / f'{name}.profile.yaml').read_text())
                self.assertEqual(profile['releasever'], 'rolling')
                repository, = profile['repositories']
                self.assertEqual(repository['id'], 'eternal')
                self.assertEqual(repository['baseurl'], 'https://packages.eternal.sturla.tech/$releasever/$basearch')
                self.assertNotIn('metalink', repository)
                self.assertNotIn('mirrorlist', repository)
