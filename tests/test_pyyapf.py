# -*- coding: utf-8 -*-
"""
Run the plugin against a real YAPF, with a stand-in for Sublime Text.

    python tests/test_pyyapf.py

YAPF is found on the PATH, or through the YAPF environment variable. Keep this
file valid on Python 2.6 and 3.3, which Sublime Text 2 and 3 use.
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), os.path.join(HERE, 'stubs')]

import sublime  # noqa: E402
import PyYapf  # noqa: E402

YAPF = os.environ.get('YAPF') or PyYapf.which('yapf')


class Selection(list):
    def clear(self):
        del self[:]

    def add(self, region):
        self.append(region)


class View(object):
    def __init__(self, text, selection=None, settings=None):
        self.text = text
        self.selection = Selection(selection or [sublime.Region(0, 0)])
        self.view_settings = sublime.Settings(settings or {})
        self.regions = []
        self.status = {}

    def encoding(self):
        return 'UTF-8'

    def file_name(self):
        return os.path.join(HERE, 'example.py')

    def size(self):
        return len(self.text)

    def substr(self, region):
        return self.text[region.begin():region.end()]

    def replace(self, edit, region, text):
        self.text = (
            self.text[:region.begin()] + text + self.text[region.end():]
        )

    def sel(self):
        return self.selection

    def settings(self):
        return self.view_settings

    def erase_regions(self, key):
        self.regions = []

    def erase_status(self, key):
        self.status = {}

    def set_status(self, key, value):
        self.status[key] = value

    def add_regions(self, key, regions, *args):
        self.regions = regions

    def rowcol(self, point):
        return self.text[:point].count('\n'), 0

    def text_point(self, row, col):
        return sum(len(x) + 1 for x in self.text.split('\n')[:row]) + col

    def line(self, point):
        return sublime.Region(point, self.text.find('\n', point))

    def visible_region(self):
        return sublime.Region(0, 0)

    def viewport_position(self):
        return 0

    def show(self, point):
        pass

    def set_viewport_position(self, position):
        pass

    def score_selector(self, point, selector):
        return 1

    def run_command(self, name):
        assert name == 'yapf_document'
        PyYapf.YapfDocumentCommand(self).run(None)


class PluginTest(unittest.TestCase):
    def setUp(self):
        del sublime.errors[:]
        sublime.plugin_settings.clear()
        sublime.plugin_settings.update({
            'yapf_command': YAPF,
            'use_stdin': True,
            'use_entire_file_if_no_selection': True,
            'default_encoding': 'UTF-8',
            'config': {'based_on_style': 'pep8'},
        })

    def configure(self, **settings):
        sublime.plugin_settings.update(settings)

    def highlighted(self, view):
        return [view.substr(region) for region in view.regions]

    def test_document(self):
        for use_stdin in (True, False):
            self.configure(use_stdin=use_stdin)
            view = View(u"x = { 'a':1 } # \u6211\n")
            view.run_command('yapf_document')
            self.assertEqual(
                view.text, u"x = {'a': 1}  # \u6211\n"
            )

    def test_custom_style(self):
        self.configure(config={'based_on_style': 'pep8', 'INDENT_WIDTH': 2})
        view = View('if a:\n    b=1\n')
        view.run_command('yapf_document')
        self.assertEqual(view.text, 'if a:\n  b = 1\n')

    def test_selection_keeps_indent(self):
        text = 'if a:\n    b=1\n    c=2\n'
        view = View(text, [sublime.Region(6, len(text))])
        PyYapf.YapfSelectionCommand(view).run(None)
        self.assertEqual(view.text, 'if a:\n    b = 1\n    c = 2\n')

    def test_syntax_error_highlights_line(self):
        for use_stdin in (True, False):
            self.configure(use_stdin=use_stdin)
            view = View('a = 1\nif:\n  x\n')
            view.run_command('yapf_document')
            self.assertEqual(view.text, 'a = 1\nif:\n  x\n')
            self.assertTrue('invalid syntax' in view.status[PyYapf.KEY])
            self.assertEqual(self.highlighted(view), ['if:'])

    def test_missing_yapf(self):
        self.configure(yapf_command='')
        original = PyYapf.which
        PyYapf.which = lambda name: None
        try:
            view = View('a=1\n')
            view.run_command('yapf_document')
        finally:
            PyYapf.which = original
        self.assertEqual(view.text, 'a=1\n')
        self.assertEqual(len(sublime.errors), 1)
        self.assertTrue('YAPF not found' in sublime.errors[0])

    def test_on_save(self):
        self.configure(on_save=True)
        view = View('a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a = 1\n')

    def test_on_save_ignores_matching_files(self):
        self.configure(on_save=True, onsave_ignore_fn_glob=['*.py'])
        view = View('a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a=1\n')

    def test_settings_come_from_the_formatted_view(self):
        self.configure(on_save=False)
        view = View('a=1\n', settings={'PyYapf': {'on_save': True}})
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a = 1\n')


if __name__ == '__main__':
    if not YAPF:
        sys.exit('YAPF not found. Install it or set the YAPF variable.')
    unittest.main()
