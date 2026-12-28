# -*- coding: utf-8 -*-
"""
Run the plugin against a real YAPF, with a stand-in for Sublime Text.

    python tests/test_pyyapf.py

YAPF is found on the PATH, or through the YAPF environment variable. Keep this
file valid on Python 2.6 and 3.3, which Sublime Text 2 and 3 use.
"""
import os
import shutil
import sys
import tempfile
import threading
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
    def __init__(self, text, selection=None, settings=None, path=None):
        self.path = path or os.path.join(HERE, 'example.py')
        self.text = text
        self.selection = Selection(selection or [sublime.Region(0, 0)])
        self.view_settings = sublime.Settings(settings or {})
        self.regions = []
        self.status = {}

    def encoding(self):
        return 'UTF-8'

    def file_name(self):
        return self.path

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

    def run_command(self, name, args=None):
        command = {
            'yapf_document': PyYapf.YapfDocumentCommand,
            'yapf_selection': PyYapf.YapfSelectionCommand,
        }[name]
        command(self).run(None, **(args or {}))


class PluginTest(unittest.TestCase):
    def setUp(self):
        del sublime.errors[:]
        del sublime.questions[:]
        sublime.answer = False
        PyYapf.Installer.declined = False
        sublime.plugin_settings.clear()
        sublime.plugin_settings.update({
            'yapf_command': YAPF,
            'use_stdin': True,
            'use_entire_file_if_no_selection': True,
            'default_encoding': 'UTF-8',
            'config': {'based_on_style': 'pep8'},
        })

    if not hasattr(unittest.TestCase, 'addCleanup'):
        # Python 2.6
        def addCleanup(self, function, *args):
            self.__dict__.setdefault('cleanups', []).append((function, args))

        def tearDown(self):
            for function, args in reversed(self.__dict__.get('cleanups', [])):
                function(*args)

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

    def format_in_project(self, files, settings=None):
        """Format a file two directories below the given project files."""
        root = tempfile.mkdtemp(suffix=' project')
        self.addCleanup(shutil.rmtree, root)
        source = os.path.join(root, 'package', 'module')
        os.makedirs(source)
        for name, content in files.items():
            with open(os.path.join(root, name), 'w') as fobj:
                fobj.write(content)
        view = View(
            'if a:\n    b=1\n', settings=settings,
            path=os.path.join(source, 'example.py')
        )
        view.run_command('yapf_document')
        self.assertEqual(view.status, {})
        return view.text

    def test_project_style_wins_over_plugin_config(self):
        self.configure(config={'based_on_style': 'pep8', 'INDENT_WIDTH': 8})
        for use_stdin in (True, False):
            self.configure(use_stdin=use_stdin)
            for name, section in (
                ('.style.yapf', 'style'),
                ('setup.cfg', 'yapf'),
                ('pyproject.toml', 'tool.yapf'),
            ):
                value = '"2"' if name == 'pyproject.toml' else '2'
                text = self.format_in_project({
                    name: '[%s]\nindent_width = %s\n' % (section, value)
                })
                self.assertEqual(text, 'if a:\n  b = 1\n', name)

    def test_plugin_config_without_project_style(self):
        self.configure(config={'based_on_style': 'pep8', 'INDENT_WIDTH': 8})
        text = self.format_in_project({
            'setup.cfg': '[metadata]\nname = x\n',
            'pyproject.toml': '[tool.other]\nx = 1\n',
        })
        self.assertEqual(text, 'if a:\n        b = 1\n')

    def test_sublime_project_config_wins_over_style_file(self):
        text = self.format_in_project(
            {'.style.yapf': '[style]\nindent_width = 2\n'},
            settings={'PyYapf': {'config': {'INDENT_WIDTH': 6}}}
        )
        self.assertEqual(text, 'if a:\n      b = 1\n')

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

    def hide_yapf(self):
        """Pretend that YAPF is not on the PATH."""
        original = PyYapf.which

        def restore():
            PyYapf.which = original

        PyYapf.which = lambda name: (
            None if name.startswith('yapf') else original(name)
        )
        self.addCleanup(restore)
        self.configure(yapf_command='')

    def fake_install(self, result):
        """Replace the real installation."""
        original = PyYapf.install_yapf

        def restore():
            PyYapf.install_yapf = original

        def install(target):
            if isinstance(result, Exception):
                raise result
            return result

        PyYapf.install_yapf = install
        self.addCleanup(restore)
        self.use_data_dir()
        sublime.answer = True

    def use_data_dir(self):
        # a space, as in "Application Support" and "Sublime Text"
        sublime.data_dir = tempfile.mkdtemp(suffix=' data')
        self.addCleanup(shutil.rmtree, sublime.data_dir)

    def wait(self):
        for thread in threading.enumerate():
            if thread is not threading.current_thread():
                thread.join()

    def test_missing_yapf_declined(self):
        self.hide_yapf()
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.assertEqual(view.text, 'a=1\n')
        self.assertEqual(len(sublime.questions), 1)
        self.assertEqual(len(sublime.errors), 1)
        self.assertTrue('YAPF not found' in sublime.errors[0])

        # does not ask again
        view.run_command('yapf_document')
        self.assertEqual(len(sublime.questions), 1)
        self.assertEqual(len(sublime.errors), 2)

    def test_missing_yapf_accepted(self):
        for command in ('yapf_document', 'yapf_selection'):
            self.hide_yapf()
            self.fake_install(YAPF)
            view = View('a=1\n')
            view.run_command(command)
            self.wait()
            self.assertEqual(view.text, 'a = 1\n')
            self.assertEqual(sublime.errors, [])

    def test_missing_yapf_accepted_while_saving(self):
        self.hide_yapf()
        self.fake_install(YAPF)
        self.configure(on_save=True)
        view = View('a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.wait()
        self.assertEqual(view.text, 'a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a = 1\n')
        self.assertEqual(len(sublime.questions), 1)

    def test_removed_yapf_is_offered_too(self):
        for use_stdin in (True, False):
            self.fake_install(YAPF)
            self.configure(
                yapf_command=os.path.join(HERE, 'gone', 'yapf'),
                use_stdin=use_stdin
            )
            view = View('a=1\n')
            view.run_command('yapf_document')
            self.wait()
            self.assertEqual(view.text, 'a = 1\n')
            self.assertEqual(sublime.errors, [])

    def test_project_command_is_not_replaced(self):
        sublime.answer = True
        view = View('a=1\n', settings={'PyYapf': {'yapf_command': 'gone'}})
        view.run_command('yapf_document')
        self.assertEqual(sublime.questions, [])
        self.assertEqual(len(sublime.errors), 1)

    def test_failed_install(self):
        self.hide_yapf()
        self.fake_install(PyYapf.InstallError('no network'))
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.wait()
        self.assertEqual(view.text, 'a=1\n')
        self.assertEqual(len(sublime.errors), 1)
        self.assertTrue('no network' in sublime.errors[0])
        self.assertFalse(PyYapf.Installer.running)

    def test_real_install(self):
        """Needs network access."""
        self.hide_yapf()
        self.use_data_dir()
        sublime.answer = True
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.wait()
        self.assertEqual(sublime.errors, [])
        self.assertEqual(view.text, 'a = 1\n')
        command = sublime.plugin_settings['yapf_command']
        self.assertTrue(command.startswith(sublime.data_dir))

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
