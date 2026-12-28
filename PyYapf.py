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
import errno
import fnmatch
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


class EventListener(sublime_plugin.EventListener):
    """Hook in to detect when a file is saved."""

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
