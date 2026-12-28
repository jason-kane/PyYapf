# -*- coding: utf-8 -*-
"""
Sublime Text 2, 3 and 4 Plugin to invoke YAPF on a Python file.
"""
from __future__ import print_function
try:
    import configparser
except ImportError:
    import ConfigParser as configparser

import codecs
import difflib
import errno
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import threading

import sublime
import sublime_plugin

try:
    from shutil import which
except ImportError:
    from backports.shutil_which import which

# make sure we don't choke on unicode when we reformat ourselves
u"我爱蟒蛇"

SUBLIME_3 = sys.version_info >= (3, 0)
KEY = "pyyapf"

PLUGIN_SETTINGS_FILE = "PyYapf.sublime-settings"
SUBLIME_SETTINGS_KEY = "PyYapf"

if not SUBLIME_3:
    # backport from python 3.3
    # (https://hg.python.org/cpython/file/3.3/Lib/textwrap.py)
    def indent(text, prefix, predicate=None):
        """Add 'prefix' to the beginning of selected lines in 'text'.

        If 'predicate' is provided, 'prefix' will only be added to the lines
        where 'predicate(line)' is True. If 'predicate' is not provided,
        it will default to adding 'prefix' to all non-empty lines that do not
        consist solely of whitespace characters.
        """
        if predicate is None:

            def predicate(line):
                return line.strip()

        def prefixed_lines():
            for line in text.splitlines(True):
                yield (prefix + line if predicate(line) else line)

        return ''.join(prefixed_lines())

    textwrap.indent = indent


def save_style_to_tempfile(style):
    """Build yapf style config file."""
    cfg = configparser.RawConfigParser()
    cfg.add_section('style')
    for key, value in style.items():
        cfg.set('style', key, value)

    # dump it to temporary file
    fobj, fname = tempfile.mkstemp()
    with os.fdopen(fobj, "w") as style_file:
        cfg.write(style_file)
    return fname


def find_project_style(dirname):
    """
    Find the style file YAPF would use for a directory, or None.

    This follows YAPF's own search through the parent directories. It leaves
    out ~/.config/yapf/style, which does not belong to a project.
    """
    candidates = [
        ('.style.yapf', None),
        ('setup.cfg', br'^\[yapf\]'),
        ('pyproject.toml', br'^\s*\[\s*tool\s*\.\s*yapf\s*\]'),
    ]
    dirname = os.path.abspath(dirname)
    while True:
        for name, section in candidates:
            path = os.path.join(dirname, name)
            if not os.path.isfile(path):
                continue
            if section is None:
                return path
            try:
                with open(path, 'rb') as config_file:
                    if re.search(section, config_file.read(), re.MULTILINE):
                        return path
            except (IOError, OSError):
                pass  # not readable, YAPF skips it too

        parent = os.path.dirname(dirname)
        if parent == dirname:
            return None
        dirname = parent


def dedent_text(text):
    """Strip initial whitespace from text but note how wide it is."""
    new_text = textwrap.dedent(text)
    if not new_text:
        return new_text, '', False

    # determine original indentation
    old_first = text.splitlines()[0]
    new_first = new_text.splitlines()[0]
    assert old_first.endswith(new_first), 'PyYapf: Dedent logic flawed'
    indent = old_first[:len(old_first) - len(new_first)]

    # determine if have trailing newline (when using the "yapf_selection"
    # command, it can happen that there is none)
    trailing_nl = text.endswith('\n')

    return new_text, indent, trailing_nl


def indent_text(text, indent, trailing_nl):
    """Reindent text by `indent` characters."""
    text = textwrap.indent(text, indent)

    # remove trailing newline if so desired
    if not trailing_nl and text.endswith('\n'):
        text = text[:-1]

    return text


def declared_encoding(text):
    """
    Return the encoding YAPF uses for a file with this text.

    That is the one in its "coding" comment (PEP 263), or else UTF-8.
    """
    for line in text.split('\n')[:2]:
        match = re.match(r'[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)', line)
        if match:
            try:
                return codecs.lookup(str(match.group(1))).name
            except (LookupError, UnicodeEncodeError):
                break  # YAPF reports this better than we can
        if line.strip() and not line.lstrip().startswith('#'):
            break
    return 'utf-8'


def parse_error_line(err_lines):
    """Parse YAPF output to determine line on which error occurred."""
    msg = err_lines[-1]

    # yapf: <stdin>:2:3: invalid syntax
    match = re.match(r'yapf: .*?:(\d+):\d+: ', msg)
    if match:
        return int(match.group(1))

    # yapf.yapflib.verifier.InternalError:
    #     Missing parentheses in call to 'print' (<string>, line 2)
    if '(<string>, line ' in msg:
        return int(msg.rstrip(')').rsplit(None, 1)[1]) + 1

    # lib2to3.pgen2.tokenize.TokenError: ('EOF in multi-line statement', (5, 0))
    if msg.endswith('))'):
        return int(msg.rstrip(')').rsplit(None, 2)[1].strip(',('))

    #   File "<unknown>", line 3
    #     if:
    #       ^
    # SyntaxError: invalid syntax
    if len(err_lines) >= 4:
        # a line of YAPF's own traceback goes on with ", in <function>"
        match = re.search(r', line (\d+)$', err_lines[-4])
        if match:
            return int(match.group(1))


if SUBLIME_3:
    ERROR_FLAGS = sublime.DRAW_NO_FILL | sublime.DRAW_NO_OUTLINE | sublime.DRAW_SQUIGGLY_UNDERLINE
else:
    ERROR_FLAGS = sublime.DRAW_OUTLINED


def split_command(cmd):
    """Split a command into arguments, unless it is a path to a file."""
    if os.path.isfile(cmd):
        # may contain spaces
        return [cmd]

    # use shlex.split because we should honor embedded quoted arguemnts
    return shlex.split(cmd, posix=False)


def hidden_startupinfo():
    """Hide the console window on Windows."""
    if sys.platform not in ('win32', 'cygwin'):
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags = subprocess.CREATE_NEW_CONSOLE | subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


class InstallError(Exception):
    """YAPF could not be installed."""


def run_installer(args):
    """Run one step of the installation, raise InstallError if it fails."""
    env = os.environ.copy()
    env.pop('PYTHONHOME', None)
    env.pop('PYTHONPATH', None)
    try:
        popen = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            env=env,
            startupinfo=hidden_startupinfo()
        )
    except OSError as err:
        raise InstallError(str(err))
    output = popen.communicate()[0].decode('utf-8', 'replace').strip()
    if popen.returncode != 0:
        raise InstallError(output or '%s failed' % args[0])


def install_yapf(target):
    """
    Install YAPF in a virtual environment at `target`, return its executable.

    A separate environment leaves the user's own Python alone, and also works
    where the system Python refuses "pip install".
    """
    pythons = [
        [path] + args
        for path, args in [
            (which('py'), ['-3']),
            (which('python3'), []),
            (which('python'), []),
        ] if path
    ]
    if not pythons:
        raise InstallError('Python 3 was not found.')

    windows = sys.platform == 'win32'
    bin_dir = os.path.join(target, 'Scripts' if windows else 'bin')
    suffix = '.exe' if windows else ''

    errors = []
    for python in pythons:
        try:
            run_installer(python + ['-m', 'venv', '--clear', target])
            run_installer(
                [
                    os.path.join(bin_dir, 'python' + suffix), '-m', 'pip',
                    'install', '--disable-pip-version-check', 'yapf'
                ]
            )
            return os.path.join(bin_dir, 'yapf' + suffix)
        except InstallError as err:
            errors.append('%s: %s' % (python[0], err))
    raise InstallError('\n\n'.join(errors))


class Installer:
    """Offers to install YAPF, and does so without blocking the editor."""

    running = False
    declined = False

    @classmethod
    def offer(cls, view, retry):
        """
        Ask to install YAPF. Returns False if the user does not want it.

        `retry` is the command to run once YAPF is installed, if any.
        """
        if cls.running:
            sublime.status_message('PyYapf: still installing YAPF')
            return True

        # ask once per session, otherwise "on_save" would ask on every save
        if cls.declined:
            return False
        if not sublime.ok_cancel_dialog(
            "PyYapf needs YAPF, which was not found. Install it now?\n\n"
            "This downloads YAPF from PyPI into Sublime Text's data folder. "
            "Your own Python packages are not changed.", "Install YAPF"
        ):
            cls.declined = True
            return False

        cls.running = True
        sublime.status_message('PyYapf: installing YAPF...')
        target = os.path.join(
            os.path.dirname(sublime.packages_path()), 'Package Storage',
            'PyYapf', 'venv'
        )
        threading.Thread(target=cls.work, args=(target, view, retry)).start()
        return True

    @classmethod
    def work(cls, target, view, retry):
        """Install in the background, then report on the main thread."""
        cmd = error = None
        try:
            cmd = install_yapf(target)
        except Exception as err:  # pylint: disable=broad-except
            error = str(err)
        sublime.set_timeout(lambda: cls.done(cmd, error, view, retry), 0)

    @classmethod
    def done(cls, cmd, error, view, retry):
        """Use the new YAPF, or explain why there is none."""
        cls.running = False
        if error:
            print('PyYapf: installing YAPF failed:\n%s' % error)
            sublime.error_message(
                "PyYapf could not install YAPF.\n\n%s\n\nInstall it yourself "
                "or set 'yapf_command' in PyYapf's Settings." % error[-1000:]
            )
            return

        settings = sublime.load_settings(PLUGIN_SETTINGS_FILE)
        settings.set('yapf_command', cmd)
        sublime.save_settings(PLUGIN_SETTINGS_FILE)
        sublime.status_message('PyYapf: YAPF is installed')
        if retry:
            view.run_command(retry)


class Yapf:
    """
    This class wraps YAPF invocation.

    Includes encoding/decoding and error handling.
    """

    def __init__(self, view, retry=None):
        """
        We are tied to a specific view (an open file in sublime).

        `retry` is the command to run again if YAPF had to be installed first.
        """
        self.view = view
        self.retry = retry

    def __enter__(self):
        """Sublime calls plugins 'with' a context manager."""
        self.custom_style_fname = None
        cmd = self.find_yapf()
        if not cmd or not cmd.strip():
            if not self.offer_install():
                sublime.error_message(
                    "YAPF not found. Install it or set 'yapf_command' in PyYapf's Settings."
                )
            return None

        self.popen_args = split_command(cmd)
        # use directory of current file so that custom styles are found
        # properly
        fname = self.view.file_name()
        self.popen_cwd = os.path.dirname(fname) if fname else None
        self.set_style()

        # specify encoding in environment
        self.popen_env = os.environ.copy()
        self.popen_env['LANG'] = 'UTF-8'

        self.popen_startupinfo = hidden_startupinfo()

        # clear marked regions and status
        self.view.erase_regions(KEY)
        self.view.erase_status(KEY)
        self.errors = []
        return self

    def __exit__(self, type, value, traceback):
        """Context manager cleanup."""
        if self.custom_style_fname:
            os.unlink(self.custom_style_fname)

    def set_style(self):
        """
        Choose the formatting style.

        In order: "config" in the Sublime project, the project's own style
        file, "config" in the plugin settings, and then YAPF's defaults.
        """
        project_settings = self.view.settings().get(SUBLIME_SETTINGS_KEY) or {}
        if self.popen_cwd and 'config' not in project_settings:
            style_fname = find_project_style(self.popen_cwd)
            if style_fname:
                self.debug('Using project style %s', style_fname)
                # with use_stdin YAPF finds the file by itself, otherwise it
                # would look next to our temporary file
                if not self.get_setting("use_stdin"):
                    self.popen_args += ['--style', style_fname]
                return

        custom_style = self.get_setting("config")
        if custom_style:
            # write style file to temporary file
            self.custom_style_fname = save_style_to_tempfile(custom_style)
            with open(self.custom_style_fname) as style_file:
                self.debug(
                    'Using custom style (%s):\n%s', self.custom_style_fname,
                    style_file.read().strip()
                )
            self.popen_args += ['--style', self.custom_style_fname]

    def offer_install(self):
        """Offer to install YAPF. Returns False if that was turned down."""
        # a project's own yapf_command would hide the one we install
        project = self.view.settings().get(SUBLIME_SETTINGS_KEY) or {}
        if 'yapf_command' in project:
            return False
        return Installer.offer(self.view, self.retry)

    def report_popen_error(self, err):
        """Handle YAPF not starting, which includes it having been removed."""
        missing = err.errno == errno.ENOENT and not which(self.popen_args[0])
        if missing and self.offer_install():
            return

        # always show error in popup
        msg = "You may need to install YAPF and/or configure 'yapf_command' in PyYapf's Settings."
        sublime.error_message("OSError: %s\n\n%s" % (err, msg))

    def find_yapf(self):
        """Find the yapf executable."""
        # default to what is in the settings file
        cmd = self.get_setting("yapf_command") or ""
        cmd = os.path.expanduser(cmd)

        # sublime 2.x support per https://github.com/jason-kane/PyYapf/issues/53
        if hasattr(sublime, "expand_variables"):
            cmd = sublime.expand_variables(
                cmd,
                sublime.active_window().extract_variables()
            )

        save_settings = not cmd

        for maybe_cmd in ['yapf', 'yapf3', 'yapf.exe', 'yapf3.exe']:
            if not cmd:
                cmd = which(maybe_cmd)
            if cmd:
                self.debug('Found yapf: %s', cmd)
                break

        if cmd and save_settings:
            settings = sublime.load_settings(PLUGIN_SETTINGS_FILE)
            settings.set("yapf_command", cmd)
            sublime.save_settings(PLUGIN_SETTINGS_FILE)

        return cmd

    def format(self, edit, selection=None):
        """
        Format selection (if None then formats the entire document).

        Returns region containing the reformatted text.
        """
        # determine selection to format
        if not selection:
            selection = sublime.Region(0, self.view.size())
        self.debug('Formatting selection %r', selection)

        # retrieve selected text & dedent
        text = self.view.substr(selection)
        text, indent, trailing_nl = dedent_text(text)
        self.debug('Detected indent %r', indent)

        # the encoding in Sublime Text does not matter here: YAPF expects UTF-8
        # on stdin, and decides for itself how to read a file
        use_stdin = self.get_setting("use_stdin")
        encoding = 'utf-8' if use_stdin else declared_encoding(text)
        self.debug('Passing text to YAPF as %s', encoding)
        try:
            encoded_text = text.encode(encoding)
        except UnicodeEncodeError as err:
            self.error(
                "UnicodeEncodeError: %s\n\nThe file declares that its encoding"
                " is %s, which does not have this character.", err, encoding
            )
            return

        # pass source code to be formatted on stdin?
        if use_stdin:
            # run yapf
            self.debug('Running %s in %s', self.popen_args, self.popen_cwd)
            try:
                popen = subprocess.Popen(
                    self.popen_args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.PIPE,
                    cwd=self.popen_cwd,
                    env=self.popen_env,
                    startupinfo=self.popen_startupinfo
                )
            except OSError as err:
                self.report_popen_error(err)
                return
            encoded_stdout, encoded_stderr = popen.communicate(encoded_text)
            text = encoded_stdout.decode(encoding)
        else:
            # do _not_ use stdin. this avoids a unicode defect in yapf, see
            # https://github.com/google/yapf/pull/145. the downside is that
            # .style.yapf / setup.cfg configuration is not picked up properly,
            # see https://github.com/jason-kane/PyYapf/issues/36.
            # we may permanently use stdin and remove the use_stdin option and
            # this code once the upstream bug is fixed.
            file_obj, temp_filename = tempfile.mkstemp(suffix=".py")
            try:
                temp_handle = os.fdopen(file_obj, 'wb' if SUBLIME_3 else 'w')
                temp_handle.write(encoded_text)
                temp_handle.close()
                self.popen_args += ["--in-place", temp_filename]

                self.debug('Running %s in %s', self.popen_args, self.popen_cwd)
                try:
                    popen = subprocess.Popen(
                        self.popen_args,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        cwd=self.popen_cwd,
                        env=self.popen_env,
                        startupinfo=self.popen_startupinfo
                    )
                except OSError as err:
                    self.report_popen_error(err)
                    return

                encoded_stdout, encoded_stderr = popen.communicate()

                if SUBLIME_3:
                    open_encoded = open
                else:
                    open_encoded = codecs.open

                with open_encoded(temp_filename, encoding=encoding) as fp:
                    text = fp.read()
            finally:
                os.unlink(temp_filename)

        self.debug('Exit code %d', popen.returncode)

        # handle errors (since yapf>=0.3, exit code 2 means changed, not error)
        if popen.returncode not in (0, 2):
            stderr = encoded_stderr.decode('utf-8', 'replace')
            stderr = stderr.replace(os.linesep, '\n')
            self.debug('Error:\n%s', stderr)

            # report error
            err_lines = stderr.splitlines()
            msg = err_lines[-1]
            self.error('%s', msg)

            # attempt to highlight line where error occurred
            rel_line = parse_error_line(err_lines)
            if rel_line:
                line = self.view.rowcol(selection.begin())[0]
                pt = self.view.text_point(line + rel_line - 1, 0)
                region = self.view.line(pt)
                self.view.add_regions(KEY, [region], KEY, 'cross', ERROR_FLAGS)
            return

        # adjust newlines (only necessary when use_stdin is True, since
        # [codecs.]open uses universal newlines by default)
        text = text.replace(os.linesep, '\n')

        # re-indent and replace text
        text = indent_text(text, indent, trailing_nl)
        self.view.replace(edit, selection, text)

        # return region containing modified text
        if selection.a <= selection.b:
            return sublime.Region(selection.a, selection.a + len(text))
        else:
            return sublime.Region(selection.b + len(text), selection.b)

    def debug(self, msg, *args):
        """Logger that will be caught by sublimes ~ output screen."""
        if self.get_setting('debug'):
            print('PyYapf:', msg % args)

    def error(self, msg, *args):
        """Logger to make errors as obvious as we can make them."""
        msg = msg % args

        # add to status bar
        self.errors.append(msg)
        self.view.set_status(KEY, 'PyYapf: %s' % ', '.join(self.errors))
        if self.get_setting('popup_errors'):
            sublime.error_message(msg)

    def get_setting(self, key, default_value=None):
        """Wrapper to return a single setting."""
        return get_setting(self.view, key, default_value)


def is_python(view):
    """Cosmetic sugar."""
    return view.score_selector(0, 'source.python') > 0


if not SUBLIME_3:

    class PreserveSelectionAndView:
        """
        Context manager to preserve selection and view when text is replaced.

        Sublime Text 2 sucks at this, hence the manual lifting.
        """

        def __init__(self, view):
            """Preserve the view (single open document)."""
            self.view = view

        def __enter__(self):
            """Save selection and view."""
            self.sel = list(self.view.sel())
            self.visible_region_begin = self.view.visible_region().begin()
            self.viewport_position = self.view.viewport_position()
            return self

        def __exit__(self, type, value, traceback):
            """Restore selection."""
            self.view.sel().clear()
            for s in self.sel:
                self.view.sel().add(s)

            # restore view (this is somewhat cargo cultish, not sure why a
            # single statement does not suffice)
            self.view.show(self.visible_region_begin)
            self.view.set_viewport_position(self.viewport_position)
else:

    class PreserveSelectionAndView:
        """
        Context manager to preserve selection and view when text is replaced.

        Sublime Text 3 already does a good job preserving the view.
        """

        def __init__(self, view):
            """Preserve view."""
            self.view = view

        def __enter__(self):
            """Save selection."""
            self.sel = list(self.view.sel())
            return self

        def __exit__(self, type, value, traceback):
            """Restore selection."""
            self.view.sel().clear()
            for s in self.sel:
                self.view.sel().add(s)


class YapfSelectionCommand(sublime_plugin.TextCommand):
    """
    The "yapf_selection" command formats the current selection.

    Will format the entire document if the "use_entire_file_if_no_selection"
    option is enabled.
    """

    def is_enabled(self):
        """
        Only allow yapf for python documents.

        I'm of two minds on this as I frequently use yapf to reformat
        json blobs.
        """
        return is_python(self.view)

    def run(self, edit):
        """Sublime Text executes this when you trigger the TextCommand."""
        with Yapf(self.view, retry='yapf_selection') as yapf:
            if yapf is None:
                return
            # no selection?
            no_selection = all(s.empty() for s in self.view.sel())
            if no_selection:
                if not yapf.get_setting("use_entire_file_if_no_selection"):
                    sublime.error_message('A selection is required')
                    return

                # format entire document
                with PreserveSelectionAndView(self.view):
                    yapf.format(edit)
                return

            # otherwise format all (non-empty) ones
            with PreserveSelectionAndView(self.view) as pv:
                pv.sel = []
                for s in self.view.sel():
                    if not s.empty():
                        new_s = yapf.format(edit, s)
                        pv.sel.append(new_s if new_s else s)


class YapfDocumentCommand(sublime_plugin.TextCommand):
    """The "yapf_document" command formats the current document."""

    def is_enabled(self):
        """
        Only allow yapf for python documents.

        I'm of two minds on this as I frequently use yapf to reformat
        json blobs.
        """
        return is_python(self.view)

    def run(self, edit, saving=False):
        """Sublime Text executes this when you trigger the TextCommand."""
        # formatting again after a save would leave the file with unsaved changes
        retry = None if saving else 'yapf_document'
        with PreserveSelectionAndView(self.view):
            with Yapf(self.view, retry=retry) as yapf:
                if yapf is not None:
                    yapf.format(edit)


# The code shown in the preview. It is meant to react to as many of YAPF's
# options as possible. Kept in a string because the package may be zipped.
PREVIEW_EXAMPLE = '''\
# An example for PyYapf
"""An example. Edit it, or replace it with code of your own."""
import os
from a_very_long_or_indented_module_name import (first_long_name, second_long_name, third_name)
DEBUG = True
class Shape(object):

    """Something that can be drawn."""
    def __init__(self, name, width = 10, height = 20, *args, **kwargs):
        self.name = name  # a trailing comment
        self.area = width*height + 2*(width - 1) / 4

        self.size = width ** 2
    class Meta:
        abstract = True

    def describe(self, prefix: str='', maximum_length: int=80, separator: str=', ', suffix=None) -> str:
        if not self.name: return prefix
        def shorten(text): return text[1 : maximum_length - 1]
        return shorten(separator.join([prefix, self.name, str(self.area), str(self.size), str(suffix)]))
CONFIG = {'name': 'example', 'sizes': [1, 2, 3,], 'point': (1, 2,), 'nested': {'first_key': 'first value', 'second_key': 'second value'}}
SHORT = {'key': 'value'}
SINGLE = (1, )
PAIR = [1, 2]
MESSAGES = {'a_rather_long_dictionary_key': 'a string value that is much too long for the line' + str(DEBUG), 'short': 1,
    ('a tuple used as a key, with a long first element', 'and a second element'): 'value'}
MATRIX = [
    1, 2, 3,
    4, 5, 6  # the last row
]
def process(items, callback=None, retries=3):
    result = some_object.filter(name='first', active=True).exclude(size=None).order_by('name').first_or_default()
    total = [item.price * item.quantity for item in items if item.is_available and item.quantity > 0]
    if (result is None and callback is not None or retries > 10 and total) or not os.path.exists('/tmp/example'):
        raise ValueError('Something went wrong with %s after %d retries' % (result, retries), items)
    flags = (os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_TRUNC | os.O_APPEND | os.O_NONBLOCK)
    amount = (first_long_amount + second_long_amount - third_long_amount + fourth_long_amount * 2)
    names = {item.name_of_item: item.price_including_tax for item in items if item.is_available}
    register(result, total, )
    label = 'a long label for many items' if len(items) > 100 else 'a label for only a few items' + str(flags)
    ordered = sorted(items, key=lambda item: (item.category_name, item.price_including_tax, item.name_of_item))
    callback({'result': result, 'total': total, 'label': label, 'ordered': ordered, 'flags': flags})
    some_function_with_a_long_name(first_argument, second_argument)(third_argument_of_the_call, -retries)
    values = items[retries+1 : len(items)-1]
    x = 1       # comments that
    longer = 2  # are aligned
    return first_function(a=1, b=2), second_function(items, *values, key = 'value', **CONFIG), x if longer else -x
'''

BASE_STYLE_DOC = [
    ' The predefined style to start from: pep8, google, yapf or facebook.'
]

PREVIEW_DELAY = 300  # milliseconds without typing before YAPF runs

STRING_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.DOTALL
)
STRING_OR_LAST_COMMA = re.compile(r'"(?:\\.|[^"\\])*"|,(?=\s*[}\]])')


def blank_comments(text):
    """Replace the comments in Sublime's JSON by as many spaces."""
    return STRING_OR_COMMENT.sub(
        lambda match: match.group()
        if match.group().startswith('"') else ' ' * len(match.group()), text
    )


def plain_json(text):
    """
    Turn Sublime's JSON into standard JSON.

    Everything stays at the same position, so that positions in the result
    can be used to edit the original.
    """
    return STRING_OR_LAST_COMMA.sub(
        lambda match: match.group()
        if match.group().startswith('"') else ' ', blank_comments(text)
    )


def json_members(text, pos):
    """
    Find the members of the JSON object that starts at `pos`.

    Returns {key: (value, begin, end)}, with the position of the value.
    """
    decoder = json.JSONDecoder()

    def skip(pos):
        while text[pos] in ' \t\r\n,:':
            pos += 1
        return pos

    members = {}
    pos = skip(pos + 1)
    while text[pos] != '}':
        key, pos = decoder.raw_decode(text, idx=pos)
        begin = skip(pos)
        value, pos = decoder.raw_decode(text, idx=begin)
        members[key] = (value, begin, pos)
        pos = skip(pos)
    return members


def find_config(text):
    """
    Find "config" in the text of a settings file.

    Returns (value, begin, end), or None. Raises ValueError if the text is not
    valid.
    """
    text = plain_json(text)
    if not text.strip():
        return None
    if not isinstance(json.loads(text), dict):
        raise ValueError('the settings must be inside { }')
    config = json_members(text, text.index('{')).get('config')
    if config and not isinstance(config[0], dict):
        raise ValueError('"config" must be inside { }')
    return config


def base_style(config):
    """Return the name of the predefined style that a config starts from."""
    for key, value in config.items():
        if key.lower() == 'based_on_style':
            return str(value).lower()
    return 'pep8'


def parse_style_help(text):
    """
    Parse the output of "yapf --style-help".

    Returns a list of (option, value, lines of documentation).
    """
    options = []
    doc = []
    for line in text.splitlines():
        if line.startswith('#'):
            doc.append(line[1:].rstrip())
        elif '=' in line:
            key, value = line.split('=', 1)
            if value in ('True', 'False'):
                value = value == 'True'
            elif re.match(r'-?\d+$', value):
                value = int(value)
            while doc and not doc[0]:
                del doc[0]
            while doc and not doc[-1]:
                del doc[-1]
            options.append((key.strip().upper(), value, doc))
            doc = []
    return options


def document_config(text, options):
    """
    Add all options that "config" does not have yet, with documentation.

    What is there already is not touched. Returns a list of edits, which are
    (begin, end, new text).
    """
    if not text.strip():
        return [(0, len(text), '{\n%s\n}\n' % documented_config(options))]

    config = find_config(text)
    if config is None:
        close = plain_json(text).rindex('}')
        return add_members(text, close, documented_config(options), '')

    value, begin, end = config
    present = set(key.upper() for key in value)
    missing = [option for option in options if option[0] not in present]
    if not missing:
        return []
    line = text[text.rfind('\n', 0, begin) + 1:begin]
    indentation = line[:len(line) - len(line.lstrip())]
    return add_members(
        text, end - 1, documented_options(missing, indentation + '    '),
        indentation
    )


def documented_options(options, indentation):
    """Write options the way they appear in the settings file."""
    return '\n\n'.join(
        '\n'.join(
            [(indentation + '//' + line) for line in doc] +
            ['%s"%s": %s,' % (indentation, key, json.dumps(value))]
        ) for key, value, doc in options
    )


def documented_config(options):
    """Write a complete "config"."""
    return '    "config": {\n%s\n    }' % documented_options(options, ' ' * 8)


def add_members(text, close, members, indentation):
    """Return the edits that add members to an object closed at `close`."""
    before = blank_comments(text)[:close].rstrip()
    edits = []
    if before[-1] not in '{,':
        edits.append((len(before), len(before), ','))
    start = len(text[:close].rstrip(' \t'))
    if text[start - 1] == '\n':
        edits.append((start, close, '\n%s\n%s' % (members, indentation)))
    else:
        edits.append((close, close, '\n%s\n%s' % (members, indentation)))
    return edits


def switch_base(text, old, new):
    """
    Return the edits for a config that changed to another predefined style.

    An option that still has the value of the old style gets the one of the new
    style. Otherwise "based_on_style" would have no effect, as all options are
    listed. `old` and `new` are what parse_style_help returns.
    """
    config, begin, _ = find_config(text)
    old = dict((key, json.dumps(value)) for key, value, _ in old)
    new = dict((key, json.dumps(value)) for key, value, _ in new)
    edits = []
    for key, (value, begin, end) in json_members(plain_json(text),
                                                 begin).items():
        key = key.upper()
        if key == 'BASED_ON_STYLE' or key not in old or key not in new:
            continue
        if json.dumps(value) == old[key] != new[key]:
            edits.append((begin, end, new[key]))
    return sorted(edits)


def changed_lines(old, new):
    """Return the edits that turn one text into another, line by line."""
    old = old.splitlines(True)
    new = new.splitlines(True)
    starts = [0]
    for line in old:
        starts.append(starts[-1] + len(line))
    return [
        (starts[a], starts[b], ''.join(new[c:d]))
        for tag, a, b, c, d in difflib.SequenceMatcher(None, old, new).
        get_opcodes() if tag != 'equal'
    ]


class PreviewError(Exception):
    """The preview could not be made, for a reason the user should see."""


class StylePreview:
    """
    Shows the settings next to an example that follows their "config".

    YAPF runs in a thread, so that typing is not held up. Everything else
    happens on the main thread.
    """

    # the open previews
    active = []

    # held while YAPF runs in the background, so that it runs once at a time
    lock = threading.Lock()

    def __init__(self, window):
        self.window = window
        self.command = None  # how to start YAPF
        self.settings_view = None
        self.filled = False  # the settings are loaded and documented
        self.styles = {}  # what parse_style_help returns, by predefined style
        self.base = None  # the predefined style the listed options are from
        self.changes = 0  # counts changes, to notice outdated results

        self.source = self.shown = PREVIEW_EXAMPLE
        self.example_view = window.new_file()
        self.example_view.set_name('PyYapf: Example')
        self.example_view.set_scratch(True)
        self.example_view.set_syntax_file(
            'Packages/Python/Python.%s' %
            ('sublime-syntax' if SUBLIME_3 else 'tmLanguage')
        )
        window.set_view_index(self.example_view, 1, 0)
        self.active.append(self)
        self.edit(self.example_view, [(0, 0, self.source)])

    @classmethod
    def find(cls, view):
        """Return the preview that a view belongs to, or None."""
        for preview in cls.active:
            for other in (preview.example_view, preview.settings_view):
                if other is not None and other.id() == view.id():
                    return preview
        return None

    @staticmethod
    def edit(view, edits):
        """Change the text of a view."""
        view.run_command(
            'yapf_preview_edit', {'edits': [list(edit) for edit in edits]}
        )

    @staticmethod
    def text(view):
        """Return the whole text of a view."""
        return view.substr(sublime.Region(0, view.size()))

    def start(self):
        """Find YAPF, installing it if necessary, and open the settings."""
        yapf = Yapf(self.example_view, retry='yapf_preview_start')
        command = yapf.find_yapf()
        if not command or not command.strip():
            if not yapf.offer_install():
                sublime.error_message(
                    "YAPF not found. Install it or set 'yapf_command' in PyYapf's Settings."
                )
            return
        yapf.popen_args = self.command = split_command(command)
        try:
            self.style_options('pep8')
        except OSError as err:
            yapf.report_popen_error(err)
            return
        except PreviewError as err:
            sublime.error_message('PyYapf: %s' % err)
            return

        # not before YAPF is found, as that can change the settings file
        self.window.focus_group(0)
        self.settings_view = self.window.open_file(
            os.path.join(
                sublime.packages_path(), 'User', PLUGIN_SETTINGS_FILE
            )
        )
        if not self.settings_view.is_loading():
            self.fill()

    def fill(self):
        """List all options in the settings. The user decides about saving."""
        if self.filled:
            return
        self.filled = True
        text = self.text(self.settings_view)
        try:
            config = find_config(text)
            base = base_style(config[0]) if config else 'pep8'
            edits = document_config(text, self.style_options(base))
        except (ValueError, PreviewError) as err:
            # leave the file alone, and go on once the user has corrected it
            self.report(str(err))
            return
        self.base = base
        if edits:
            self.edit(self.settings_view, edits)
        self.changed(0)

    def modified(self, view):
        """React to a change in one of the views."""
        if view.id() == self.example_view.id():
            text = self.text(view)
            if text != self.shown:
                # the user's own code, formatted at the next change of style
                self.source = self.shown = text
        elif self.filled:
            self.changed(PREVIEW_DELAY)

    def changed(self, delay):
        """Update the example after a delay, unless there are more changes."""
        self.changes += 1
        number = self.changes
        sublime.set_timeout(lambda: self.update(number), delay)

    def outdated(self, number):
        """Tell if something changed in the meantime."""
        return number != self.changes or self not in self.active

    def update(self, number):
        """Format the example with the config as it is now."""
        if self.outdated(number):
            return
        try:
            config = find_config(self.text(self.settings_view))
        except ValueError as err:
            self.report('settings are not valid: %s' % err)
            return
        args = (number, config[0] if config else {}, self.source)
        threading.Thread(target=self.work, args=args).start()

    def work(self, number, config, source):
        """Run YAPF in the background, then go on in the main thread."""
        error = text = None
        base = base_style(config)
        with self.lock:
            if self.outdated(number):
                return
            try:
                # first, as this also finds out if there is such a style
                self.style_options(base)
                text = self.format(config, source)
            except Exception as err:  # pylint: disable=broad-except
                error = str(err)
        sublime.set_timeout(
            lambda: self.done(number, base, source, text, error), 0
        )

    def done(self, number, base, source, text, error):
        """Show the result."""
        if self.outdated(number):
            return
        if error:
            self.report(error)
            return

        old_base = self.base
        self.base = base
        if old_base not in (None, base):
            edits = switch_base(
                self.text(self.settings_view), self.styles[old_base],
                self.styles[base]
            )
            if edits:
                # this is a change like any other, so it updates the example
                self.edit(self.settings_view, edits)
                return

        self.settings_view.erase_status(KEY)
        if source != self.source:
            return  # do not overwrite what the user just typed
        edits = changed_lines(self.shown, text)
        self.shown = text
        if edits:
            self.edit(self.example_view, edits)
            self.example_view.show(edits[0][0])

    def report(self, error):
        """Show an error, and leave the example as it is."""
        self.settings_view.set_status(KEY, 'PyYapf: %s' % error)

    def style_options(self, base):
        """Return all options with their values in a predefined style."""
        if base not in self.styles:
            options = parse_style_help(
                self.run_yapf(['--style-help', '--style', base])
            )
            if not options:
                raise PreviewError("'yapf_command' did not list any options")
            # YAPF leaves this one out
            self.styles[base] = [('BASED_ON_STYLE', base, BASE_STYLE_DOC)
                                 ] + options
        return self.styles[base]

    def format(self, config, source):
        """Format source code according to a config."""
        style_fname = save_style_to_tempfile(config)
        try:
            return self.run_yapf(['--style', style_fname], source)
        finally:
            os.unlink(style_fname)

    def run_yapf(self, args, text=''):
        """Run YAPF and return its output."""
        env = os.environ.copy()
        env['LANG'] = 'UTF-8'
        popen = subprocess.Popen(
            self.command + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            env=env,
            # Python 2 would pass the pipes on to any YAPF started meanwhile,
            # and each would wait for the other. Not possible on Windows there.
            close_fds=sys.platform != 'win32',
            startupinfo=hidden_startupinfo()
        )
        stdout, stderr = popen.communicate(text.encode('utf-8'))
        if popen.returncode not in (0, 2):
            lines = stderr.decode('utf-8', 'replace').strip().splitlines()
            raise PreviewError(lines[-1] if lines else 'YAPF failed')
        return stdout.decode('utf-8').replace(os.linesep, '\n')


class YapfPreviewStyleCommand(sublime_plugin.WindowCommand):
    """
    The "yapf_preview_style" command opens the settings beside an example.

    The example is formatted again whenever "config" changes.
    """

    def run(self):
        """Sublime Text executes this when you trigger the WindowCommand."""
        sublime.run_command('new_window')
        window = sublime.active_window()
        window.run_command(
            'set_layout', {
                'cols': [0.0, 0.5, 1.0],
                'rows': [0.0, 1.0],
                'cells': [[0, 0, 1, 1], [1, 0, 2, 1]]
            }
        )
        StylePreview(window).start()


class YapfPreviewStartCommand(sublime_plugin.TextCommand):
    """Goes on with a preview after YAPF has been installed."""

    def run(self, edit):
        """Run on the example."""
        preview = StylePreview.find(self.view)
        if preview:
            preview.start()


class YapfPreviewEditCommand(sublime_plugin.TextCommand):
    """Applies edits, since only a TextCommand can change a view."""

    def run(self, edit, edits):
        """`edits` is a sorted list of [begin, end, new text]."""
        selection = self.view.sel()
        only_cursors = all(region.empty() for region in selection)
        for begin, end, text in reversed(edits):
            self.view.replace(edit, sublime.Region(begin, end), text)
        if only_cursors:
            # Sublime Text selects the text that is inserted at a cursor
            points = [region.begin() for region in selection]
            selection.clear()
            for point in points:
                selection.add(sublime.Region(point, point))


class EventListener(sublime_plugin.EventListener):
    """Hook in to detect when a file is saved, or changed in a preview."""

    def on_load(self, view):  # pylint: disable=no-self-use
        """The settings file of a preview has been read."""
        preview = StylePreview.find(view)
        if preview:
            preview.fill()

    def on_modified(self, view):  # pylint: disable=no-self-use
        """Keep the preview up to date."""
        preview = StylePreview.find(view)
        if preview:
            preview.modified(view)

    def on_close(self, view):  # pylint: disable=no-self-use
        """A preview needs both of its views."""
        preview = StylePreview.find(view)
        if preview:
            StylePreview.active.remove(preview)

    def on_pre_save(self, view):  # pylint: disable=no-self-use
        """Before we let ST save the file, run yapf on it."""
        if get_setting(view, 'on_save'):
            if view.file_name() and get_setting(view, "onsave_ignore_fn_glob"):
                for pattern in get_setting(view, "onsave_ignore_fn_glob"):
                    if fnmatch.fnmatch(view.file_name(), pattern):
                        print(
                            'PyYapf: Skipping yapf, matches pattern {0}'.
                            format(pattern)
                        )
                        return

            view.run_command('yapf_document', {'saving': True})


def get_setting(view, key, default_value=None):
    """Retrieve a key from the settings file."""
    # 1. check sublime settings (this includes project settings)
    settings = view.settings()
    config = settings.get(SUBLIME_SETTINGS_KEY)
    if config is not None and key in config:
        return config[key]

    # 2. check plugin settings
    settings = sublime.load_settings(PLUGIN_SETTINGS_FILE)
    return settings.get(key, default_value)
