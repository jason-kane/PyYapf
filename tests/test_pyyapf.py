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
    def __init__(
        self, text, selection=None, settings=None, path=None,
        encoding='UTF-8', syntax='source.python'
    ):
        self.file_encoding = encoding
        self.syntax = syntax
        self.path = path or os.path.join(HERE, 'example.py')
        self.text = text
        self.selection = Selection(selection or [sublime.Region(0, 0)])
        self.view_settings = sublime.Settings(settings or {})
        self.regions = []
        self.status = {}

    def encoding(self):
        return self.file_encoding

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
        # like Sublime Text, move the selections that come after the change
        shift = len(text) - (region.end() - region.begin())
        for other in self.selection:
            if other.begin() >= region.end():
                other.a += shift
                other.b += shift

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
        return int(selector == self.syntax)

    def run_command(self, name, args=None):
        command = {
            'yapf_document': PyYapf.YapfDocumentCommand,
            'yapf_selection': PyYapf.YapfSelectionCommand,
        }[name]
        command(self).run(None, **(args or {}))


class Output(object):
    """Collects what is printed to Sublime Text's console."""

    def __init__(self):
        self.text = ''

    def write(self, text):
        self.text += text

    def flush(self):
        pass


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

    def replace(self, owner, name, value):
        """Replace an attribute for the duration of a test."""
        self.addCleanup(setattr, owner, name, getattr(owner, name))
        setattr(owner, name, value)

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

    def test_on_save_disabled(self):
        self.configure(on_save=False)
        view = View('a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a=1\n')

    def test_on_save_formats_files_that_match_no_pattern(self):
        self.configure(on_save=True, onsave_ignore_fn_glob=['*.pyx', '*.pyi'])
        view = View('a=1\n')
        PyYapf.EventListener().on_pre_save(view)
        self.assertEqual(view.text, 'a = 1\n')

    def test_only_enabled_for_python(self):
        for command in (PyYapf.YapfDocumentCommand, PyYapf.YapfSelectionCommand):
            self.assertTrue(command(View('')).is_enabled())
            self.assertFalse(command(View('', syntax='text.html')).is_enabled())

    def test_empty_document(self):
        for use_stdin in (True, False):
            self.configure(use_stdin=use_stdin)
            view = View('')
            view.run_command('yapf_document')
            self.assertEqual(view.text, '')
            self.assertEqual(view.status, {})

    def test_document_keeps_the_cursor(self):
        view = View('a=1\nb=2\n', [sublime.Region(2, 2)])
        view.run_command('yapf_document')
        self.assertEqual([(s.a, s.b) for s in view.sel()], [(2, 2)])

    def test_several_selections(self):
        # the empty one in the middle is not formatted
        view = View(
            'a=1\nb=2\nc=3\n',
            [sublime.Region(0, 4), sublime.Region(5, 5), sublime.Region(8, 12)]
        )
        view.run_command('yapf_selection')
        self.assertEqual(view.text, 'a = 1\nb=2\nc = 3\n')
        selected = [view.substr(s) for s in view.sel() if not s.empty()]
        self.assertEqual(selected, ['a = 1\n', 'c = 3\n'])

    def test_backwards_selection_stays_backwards(self):
        view = View('a=1\nb=2\n', [sublime.Region(4, 0)])
        view.run_command('yapf_selection')
        self.assertEqual(view.text, 'a = 1\nb=2\n')
        self.assertEqual([(s.a, s.b) for s in view.sel()], [(6, 0)])

    def test_selection_without_trailing_newline(self):
        view = View('a=1\nb=2\n', [sublime.Region(0, 3)])
        view.run_command('yapf_selection')
        self.assertEqual(view.text, 'a = 1\nb=2\n')

    def test_selection_required(self):
        self.configure(use_entire_file_if_no_selection=False)
        view = View('a=1\n')
        view.run_command('yapf_selection')
        self.assertEqual(view.text, 'a=1\n')
        self.assertEqual(sublime.errors, ['A selection is required'])

    def test_syntax_error_in_selection(self):
        text = 'a=1\nb=2\nif:\n  x\n'
        view = View(text, [sublime.Region(4, len(text))])
        view.run_command('yapf_selection')
        self.assertEqual(view.text, text)
        self.assertEqual(self.highlighted(view), ['if:'])
        self.assertEqual(
            [(s.a, s.b) for s in view.sel()], [(4, len(text))]
        )

    def test_fixing_the_error_clears_the_highlight(self):
        view = View('if:\n  x\n')
        view.run_command('yapf_document')
        self.assertTrue(view.regions and view.status)
        view.text = 'a=1\n'
        view.run_command('yapf_document')
        self.assertEqual((view.regions, view.status), ([], {}))

    def test_popup_errors(self):
        self.configure(popup_errors=True)
        view = View('if:\n  x\n')
        view.run_command('yapf_document')
        self.assertEqual(len(sublime.errors), 1)
        self.assertTrue('invalid syntax' in sublime.errors[0])

    def test_error_lines_of_older_yapf(self):
        for expected, output in (
            (3, "InternalError: Missing parentheses (<string>, line 2)"),
            (5, "TokenError: ('EOF in multi-line statement', (5, 0))"),
            (3, 'File "<unknown>", line 3\n  if:\n    ^\nSyntaxError: invalid'),
            (None, 'something else'),
            (None, '  File "errors.py", line 37, in Msg\n  x\n  ^\nIndexError: y'),
        ):
            line = PyYapf.parse_error_line(output.split('\n'))
            self.assertEqual(line, expected, output)

    def test_every_kind_of_encoding(self):
        # these are the names Sublime Text gives, not Python's
        for encoding in (
            'UTF-8 with BOM', 'UTF-16 LE', 'UTF-16 BE with BOM',
            'Western (Windows 1252)', 'Western (ISO 8859-1)',
            'Cyrillic (KOI8-R)', 'DOS (CP 437)', 'Undefined', None
        ):
            for use_stdin in (True, False):
                self.configure(use_stdin=use_stdin)
                view = View(u"x = '\xe9'  \n", encoding=encoding)
                view.run_command('yapf_document')
                self.assertEqual(view.status, {}, encoding)
                self.assertEqual(view.text, u"x = '\xe9'\n", encoding)

    def test_coding_comment(self):
        for coding, char in (
            ('latin-1', u'\xe9'), ('cp1252', u'\u20ac'), ('gbk', u'\u6211'),
            ('utf-8', u'\u6211')
        ):
            for use_stdin in (True, False):
                if coding == 'gbk' and not use_stdin:
                    continue  # YAPF 0.43 itself fails on such a file
                self.configure(use_stdin=use_stdin)
                start = u"#!/usr/bin/python\n# -*- coding: %s -*-\n" % coding
                view = View(start + u"x = '%s'  \n" % char)
                view.run_command('yapf_document')
                self.assertEqual(view.status, {}, coding)
                self.assertEqual(view.text, start + u"x = '%s'\n" % char)

    def test_declared_encoding(self):
        for expected, text in (
            ('utf-8', ''),
            ('utf-8', 'x = 1\n# coding: latin-1\n'),
            ('iso8859-1', '\n# coding: latin-1\n'),
            ('utf-8', '#\n#\n# coding: latin-1\n'),
            ('utf-8', '# coding: no-such-encoding\n'),
        ):
            self.assertEqual(PyYapf.declared_encoding(text), expected, text)

    def test_text_that_does_not_fit_the_coding_comment(self):
        self.configure(use_stdin=False)
        text = u"# coding: ascii\nx = '\u6211'  \n"
        view = View(text)
        view.run_command('yapf_document')
        self.assertEqual(view.text, text)
        self.assertTrue('UnicodeEncodeError' in view.status[PyYapf.KEY])

    def test_debug_output(self):
        self.configure(debug=True)
        output = Output()
        self.replace(sys, 'stdout', output)
        View('a=1\n').run_command('yapf_document')
        for expected in ('Passing text to YAPF as utf-8', 'Using custom style', 'Running'):
            self.assertTrue(expected in output.text, expected)

    def test_yapf_found_on_path_is_saved(self):
        self.configure(yapf_command='')
        self.replace(
            PyYapf, 'which', lambda name: YAPF if name == 'yapf3' else None
        )
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.assertEqual(view.text, 'a = 1\n')
        self.assertEqual(sublime.plugin_settings['yapf_command'], YAPF)

    def test_split_command(self):
        self.assertEqual(
            PyYapf.split_command('python3 -m yapf'), ['python3', '-m', 'yapf']
        )
        directory = tempfile.mkdtemp(suffix=' space')
        self.addCleanup(shutil.rmtree, directory)
        path = os.path.join(directory, 'yapf')
        open(path, 'w').close()
        self.assertEqual(PyYapf.split_command(path), [path])

    def test_yapf_that_cannot_start(self):
        # it exists, so installing it is not the answer
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        self.configure(yapf_command='"%s"' % directory)
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.assertEqual(view.text, 'a=1\n')
        self.assertEqual(len(sublime.errors), 1)
        self.assertTrue(sublime.errors[0].startswith('OSError'))

    def test_no_second_install_while_installing(self):
        self.hide_yapf()
        self.replace(PyYapf.Installer, 'running', True)
        view = View('a=1\n')
        view.run_command('yapf_document')
        self.assertEqual(sublime.questions, [])
        self.assertEqual(sublime.errors, [])

    def failed_install(self):
        """Run install_yapf, which must fail, and return the message."""
        try:
            PyYapf.install_yapf(os.path.join(HERE, 'unused'))
        except PyYapf.InstallError as err:
            return str(err)
        self.fail('InstallError was not raised')

    def test_install_without_python(self):
        self.replace(PyYapf, 'which', lambda name: None)
        self.assertTrue('Python 3 was not found' in self.failed_install())

    def test_install_tries_every_python(self):
        broken = {'python3': os.path.join(HERE, 'gone'), 'python': sys.executable}
        self.replace(PyYapf, 'which', broken.get)
        original = PyYapf.run_installer

        def run(args):
            if args[0] == sys.executable:
                args = [sys.executable, '-c', 'import sys; sys.exit("no venv")']
            original(args)

        self.replace(PyYapf, 'run_installer', run)
        message = self.failed_install()
        self.assertTrue(broken['python3'] in message, message)
        self.assertTrue('no venv' in message, message)


if __name__ == '__main__':
    if not YAPF:
        sys.exit('YAPF not found. Install it or set the YAPF variable.')
    unittest.main()
