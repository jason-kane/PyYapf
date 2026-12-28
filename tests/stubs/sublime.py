"""Minimal stand-in for the parts of the Sublime Text API the plugin uses."""

DRAW_NO_FILL = 1
DRAW_NO_OUTLINE = 2
DRAW_SQUIGGLY_UNDERLINE = 4
DRAW_OUTLINED = 8

errors = []


class Region(object):
    def __init__(self, a, b):
        self.a = a
        self.b = b

    def begin(self):
        return min(self.a, self.b)

    def end(self):
        return max(self.a, self.b)

    def empty(self):
        return self.a == self.b


class Settings(dict):
    def set(self, key, value):
        self[key] = value


plugin_settings = Settings()


class OtherTab(object):
    """The active tab, which is not always the file being formatted."""

    def settings(self):
        return Settings()


class Window(object):
    def active_view(self):
        return OtherTab()

    def extract_variables(self):
        return {}


def active_window():
    return Window()


def expand_variables(value, variables):
    return value


def load_settings(name):
    return plugin_settings


def save_settings(name):
    pass


def error_message(msg):
    errors.append(msg)
