"""Tests for claudlobby/dotenv.py's reader. Its writer is tested in test_env_writer.py."""

from __future__ import annotations

import pytest

from claudlobby.dotenv import read, written
from claudlobby.standalone import env_files


class TestRead:
    def test_an_embedded_single_quote_in_the_shell_form(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("""export TOKEN='it'"'"'s a string'\n""")
        assert read(env_file) == env_files.read(env_file) == {"TOKEN": "it's a string"}

    def test_a_start_skips_only_unsupported_lines_and_keeps_literal_quotes(self, tmp_path):
        path = tmp_path / ".env"
        path.write_bytes(
            b"  # comment\nA=one\nNO=$(private)\nBAD=value; false\n"
            b"export SAVED=' | $() ` ; # '\nNO=\xff\nA= # empty wins\n"
            b"BAD='unfinished\nLAST=ok"
        )
        skipped = []
        assert env_files.read(path, skipped=skipped) == {"A": "", "SAVED": " | $() ` ; # ", "LAST": "ok"}
        assert skipped == [3, 4, 6, 8]

    def test_read_skips_comments_and_blanks(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("# comment\n\nexport FOO='bar'\n")
        assert read(env_file) == {"FOO": "bar"}

    def test_read_missing_file(self, tmp_path):
        assert read(tmp_path / "nonexistent") == {}

    def test_a_file_that_is_not_utf8_is_named_with_its_line_and_without_its_text(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_bytes(b"A=1\n# note\nTOKEN=fake\xe9value\n")
        with pytest.raises(UnicodeDecodeError) as refused:
            read(env_file)
        assert str(refused.value) == f"{env_file} is not text (line 3)"

    def test_read_value_with_equals(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("URL=https://example.com?a=1&b=2\n")
        assert read(env_file) == {"URL": "https://example.com?a=1&b=2"}

    def test_read_export_prefix(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("export FOO=bar\n")
        assert read(env_file) == {"FOO": "bar"}

    def test_read_whitespace_around_key(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("  export  KEY  = value  \n")
        assert read(env_file) == {"KEY": "value"}

    def test_read_skips_lines_without_equals(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("just-a-word\nFOO=bar\n")
        assert read(env_file) == {"FOO": "bar"}

    def test_read_unquoted_dollar_value_preserved(self, tmp_path):
        # bot.conf often contains lines like KEY=$OTHER_VAR — value must
        # not be shell-expanded and must remain literal "$OTHER_VAR".
        env_file = tmp_path / ".env"
        env_file.write_text("REF=$OTHER\n")
        assert read(env_file) == {"REF": "$OTHER"}


class TestWritten:
    """written() keeps each name's last line as the file holds it."""

    def test_each_names_last_line_exactly(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("# a comment\nexport A='a$b'\nB=x\r\n D = d\xa0\nexport C= c\nA=2\nno equals here\n")
        assert written(env) == {"A": "A=2", "B": "B=x\r", "D": " D = d\xa0", "C": "export C= c"}
        assert set(written(env)) == set(read(env))

    def test_a_missing_file_is_empty(self, tmp_path):
        assert written(tmp_path / "absent") == {}
