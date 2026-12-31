from shell_parser import (
    argv,
    copy_destination,
    env_mutations,
    redirect_targets,
    sed_inplace,
    segments,
    strip_comments,
    write_targets,
)


def test_comments_respect_quotes():
    assert strip_comments("echo 'a#b' # trailing").strip() == "echo 'a#b'"
    assert strip_comments("grep a#b file").strip() == "grep a#b file"


def test_segments_split_on_unquoted_separators():
    assert segments("git add . && git commit -m 'a;b'") == ["git add .", "git commit -m 'a;b'"]


def test_redirect_ampersand_does_not_split_segments():
    assert segments("git status 2>&1") == ["git status 2>&1"]
    assert segments("ls 2>&1 | head") == ["ls 2>&1", "head"]
    assert segments("cmd >&2") == ["cmd >&2"]
    assert segments("cmd &> combined.log") == ["cmd &> combined.log"]


def test_fd_duplication_is_not_a_write():
    assert redirect_targets("pytest -q 2>&1") == []
    assert redirect_targets("cmd >&2") == []
    assert redirect_targets("cmd >&1") == []
    assert redirect_targets("cmd 2>&-") == []
    assert redirect_targets("cmd 3>&1-") == []


def test_redirect_ampersand_to_a_word_is_a_write():
    """`>& word` is `&> word`; only digits/`-` after `>&` are fd duplication."""
    assert redirect_targets("echo x >& out.txt") == ["out.txt"]
    assert redirect_targets("echo x >&out.txt") == ["out.txt"]
    assert redirect_targets("git diff >& src/app.py") == ["src/app.py"]
    assert redirect_targets("echo x >&2x") == ["2x"]


def test_escaped_redirect_operator_does_not_hide_the_next_command():
    """An escaped `>`/`<` is a plain word, so the `&` is a background separator."""
    assert segments("echo \\>& git push") == ["echo \\>", "git push"]
    assert segments("echo \\<& git push") == ["echo \\<", "git push"]


def test_backslash_newline_is_dropped_before_splitting():
    """An unquoted backslash-newline is a line continuation, not part of the command."""
    assert segments("true && \\\ngit push") == ["true", "git push"]
    assert segments("true && \\\n  git push") == ["true", "git push"]


def test_redirect_after_fd_duplication_ends_at_metacharacter():
    """`2>&1>file` writes `file`; `>&` consumes only the fd word."""
    assert redirect_targets("echo x 2>&1>RG") == ["RG"]
    assert redirect_targets("echo x >&2>RG") == ["RG"]
    assert redirect_targets("echo x 2>&->RG") == ["RG"]
    assert redirect_targets("x=$(git log 2>&1)") == []
    assert redirect_targets("x=`git log 2>&1`") == []


def test_redirect_target_starting_with_metacharacter_is_an_unknown_write():
    """A target that starts with ``, `(` or `>` is still a write, not an empty word."""
    for command in (
        "echo x >`echo src/app.py`",
        "git diff > >(tee src/app.py)",
        "echo x >&`echo src/app.py`",
        "git diff >& >(tee src/app.py)",
    ):
        assert redirect_targets(command), command


def test_comment_ending_in_backslash_still_ends_at_newline():
    assert strip_comments("echo \\a # note \\\ngit push").strip() == "echo \\a \ngit push".strip()
    assert segments("echo \\a # note \\\ngit push") == ["echo \\a", "git push"]
    assert strip_comments("echo \\# a").strip() == "echo \\# a"


def test_hash_after_escaped_character_is_not_a_comment():
    """An escaped character is part of a word, so following `#` is ordinary text."""
    assert strip_comments("echo \\ #; git push") == "echo \\ #; git push"
    assert strip_comments("echo \\;#; git push") == "echo \\;#; git push"
    assert strip_comments("echo a\\\n#; git push") == "echo a\\\n#; git push"
    assert segments("echo \\ #; git push") == ["echo \\ #", "git push"]
    # `\<newline>` is deleted by the shell, so a `#` that follows a space before
    # it still starts a comment.
    assert strip_comments("echo a \\\n# note") == "echo a \\\n"


def test_escaped_quotes_inside_strings_do_not_hide_the_next_command():
    """A backslash-quote pair inside `"..."` or `$'...'` stays inside the string."""
    assert segments('git commit -m "fix \\"foo\\"" && git push') == [
        'git commit -m "fix \\"foo\\""',
        "git push",
    ]
    assert segments('git commit -m "fix \\"foo\\" bar" && git push') == [
        'git commit -m "fix \\"foo\\" bar"',
        "git push",
    ]
    assert segments('echo "a\\\\" ; git push') == ['echo "a\\\\"', "git push"]
    assert segments("echo 'a\\' ; git push") == ["echo 'a\\'", "git push"]
    assert segments("echo $'a\\'b\\'c' ; git push") == ["echo $'a\\'b\\'c'", "git push"]
    assert segments("echo $$'a\\' ; git push") == ["echo $$'a\\'", "git push"]
    assert segments('echo "a\\" #"; git push') == ['echo "a\\" #"', "git push"]
    assert segments('echo "a \\"; b\\" c"') == ['echo "a \\"; b\\" c"']
    assert strip_comments('echo "a\\" #"; git push') == 'echo "a\\" #"; git push'


def test_null_sinks_are_not_writes():
    assert redirect_targets("pytest -q >/dev/null 2>/dev/null") == []


def test_real_redirects_are_writes():
    assert redirect_targets("cmd > out.txt") == ["out.txt"]
    assert redirect_targets("cmd 2>err.log") == ["err.log"]
    assert redirect_targets("cmd &> combined.log") == ["combined.log"]


def test_sed_read_is_not_a_write():
    assert sed_inplace(argv("sed -n 243,265p f.py")) is False
    assert write_targets("sed -n 243,265p /x/scripts/orchestration_control.py") == []


def test_sed_in_place_is_a_write():
    assert sed_inplace(argv("sed -i '' -e s/a/b/ f.py")) is True
    assert write_targets("sed -i.bak s/a/b/ /x/f.py") == ["/x/f.py"]


def test_cp_counts_destination_only():
    assert write_targets("cp /x/scripts/orchestration_control.py /tmp/x") == ["/tmp/x"]
    assert copy_destination(argv("cp -t /tmp/dst a b")) == ["/tmp/dst"]
    assert copy_destination(argv("cp --target-directory=/tmp/dst a")) == ["/tmp/dst"]


def test_env_mutations():
    assert env_mutations("FOO=1 cmd --flag") == ["FOO"]
    assert env_mutations("export HERMES_X=1") == ["HERMES_X"]
    assert env_mutations("env -u HERMES_X cmd") == ["HERMES_X"]
    assert env_mutations("unset A B") == ["A", "B"]
    assert env_mutations("ls -la") == []
