"""Texts in English: leftovers of the former French version do not come back.

The program was written in French until version 0.7. Its texts, and those of the scripts and guides
that it writes in a package, are now in English.
"""
import ast
import re
import unittest
from pathlib import Path

import restore_assistant

ROOT = Path(__file__).resolve().parents[1]
# Common French words. One of them that is not also an English word is enough.
FRENCH_WORDS = re.compile(
    r"(?i)(?<![\w/.@-])(le|la|les|du|des|une|est|sont|pas|dans|pour|avec|sur|cette|ces|qui|que|il|elle|ou|et|"
    r"au|aux|fichiers?|dossiers?|jour|erreur|aucune?|sans|depuis|inconnue?|sauvegarde|paquets?|oui)"
    r"(?![\w/.@-])")
FRENCH_SIGNS = re.compile("[àâçèéêëîïôùûœÀÂÇÈÉÊËÎÏÔÙÛŒ«»]|\\b[cdjlmnst]['’](?=[aeiouyhéèê])")
# File → pieces of text that are not French: the command “du”, and “oui”, which the restore scripts still accept.
FORMER_TEXTS = {"engine.py": ("du",), "restore_package_tools.py": ("du -sh", '"oui"')}


def program_texts():
    """(file, line, text) of the strings of the program, without the docstrings."""
    for path in sorted(ROOT.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                      if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body
                      and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                for offset, line in enumerate(node.value.split("\n")):
                    yield path.name, node.lineno + offset, line


class EnglishTextsTest(unittest.TestCase):
    def test_no_french_text_in_the_program(self):
        found = []
        for name, number, text in program_texts():
            for former in FORMER_TEXTS.get(name, ()):
                text = text.replace(former, "")
            if FRENCH_WORDS.search(text) or FRENCH_SIGNS.search(text):
                found.append((name, number, text[:120]))
        self.assertEqual(found, [])

    def test_no_french_comment_in_the_program(self):
        found = [(path.name, number, line.strip()[:100]) for path in sorted(ROOT.glob("*.py"))
                 for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                 if re.search("[àâçèéêëîïôùûœ«»]", line)]
        self.assertEqual(found, [])

    def test_the_assistant_answers_in_the_language_of_the_user(self):
        for prompt in (restore_assistant.chatgpt_restore_prompt(), restore_assistant.desktop_commander_setup_prompt()):
            self.assertIn("in the language they use", " ".join(prompt.split()))


if __name__ == "__main__":
    unittest.main()
