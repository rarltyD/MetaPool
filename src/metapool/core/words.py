"""A text that is said later, in the language of whoever reads it.

Linux does the work and the window shows it, so a text keeps its {fields} apart from its words until somebody asks for it
in a language. The translations are the window's own (gui/locales). Numbers are written as the language writes them.
"""

from __future__ import annotations

from metapool.gui import i18n


def number(value: float, digits: int = 0, language: str = "en") -> str:
    return i18n.number(value, digits, language)


class Text:
    """An English text and what stands in its fields: a word, a number, (a number, its digits), a Percent, a list, another Text."""

    def __init__(self, text: str, /, **values):
        self.text, self.values = text, values

    def shown(self, language: str = "en") -> str:
        return i18n.translate(self.text, language, **{name: _shown(value, language) for name, value in self.values.items()})

    def __str__(self) -> str:
        return self.shown()


class Percent:
    """A percentage in the field of a text: the language says how its sign is written."""

    def __init__(self, value: float, digits: int = 0):
        self.value, self.digits = value, digits

    def shown(self, language: str = "en") -> str:
        return i18n.percent(self.value, self.digits, language)


def joined(texts: list[Text], between: str) -> Text:
    """Several texts as one."""
    return Text(between.join(f"{{t{place}}}" for place in range(len(texts))), **{f"t{place}": text for place, text in enumerate(texts)})


class SaidError(RuntimeError):
    """What went wrong, for the user."""

    def __init__(self, text: str, /, **values):
        self.text = Text(text, **values)
        super().__init__(str(self.text))

    def shown(self, language: str = "en") -> str:
        return self.text.shown(language)


def _shown(value, language: str) -> str:
    if isinstance(value, (Text, Percent)):
        return value.shown(language)
    if isinstance(value, tuple):
        return number(*value, language)
    if isinstance(value, list):
        return ", ".join(_shown(item, language) for item in value)
    return number(value, 0, language) if isinstance(value, int) else str(value)
