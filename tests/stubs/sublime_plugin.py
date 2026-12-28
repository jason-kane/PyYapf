"""Minimal stand-in for Sublime Text's sublime_plugin module."""


class TextCommand(object):
    def __init__(self, view):
        self.view = view


class EventListener(object):
    pass
