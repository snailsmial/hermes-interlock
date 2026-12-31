from shell_parser import (
    argv,
    copy_destination,
    env_mutations,
    find_mutates,
    normalize_binary,
    recursive_delete_targets,
    redirect_targets,
    sed_inplace,
    sed_script_writes,
    segments,
    strip_comments,
    strip_wrappers,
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
    assert copy_destination(argv("cp -t /tmp/dst a b")) == ["/tmp/dst/a", "/tmp/dst/b"]
    assert copy_destination(argv("cp --target-directory=/tmp/dst a")) == ["/tmp/dst/a"]


def test_env_mutations():
    assert env_mutations("FOO=1 cmd --flag") == ["FOO"]
    assert env_mutations("export HERMES_X=1") == ["HERMES_X"]
    assert env_mutations("env -u HERMES_X cmd") == ["HERMES_X"]
    assert env_mutations("unset A B") == ["A", "B"]
    assert env_mutations("ls -la") == []


def test_segments_skip_heredoc_bodies():
    """A quote or comment character inside a heredoc body is data, not shell syntax."""
    command = "cat > f <<'EOF'\ndon't\npath = \"C:\\dir\\\"\n# not a comment\nEOF\ngit push"
    assert segments(command) == ["cat > f <<'EOF'", "git push"]
    assert strip_comments(command).endswith("EOF\ngit push")
    assert segments("cat <<-EOF\n\tdon't\n\tEOF\ngit push") == ["cat <<-EOF", "git push"]
    assert segments("cat << EOF\nunbalanced '\nEOF\ngit push") == ["cat << EOF", "git push"]


def test_read_target_handles_quotes_and_escaped_quotes():
    assert redirect_targets('echo x > "RG"') == ["RG"]
    assert redirect_targets("echo x > 'RG'") == ["RG"]
    assert redirect_targets('echo "a\\"" > RG') == ["RG"]
    assert redirect_targets('echo "a\\"" > "RG"') == ["RG"]
    assert redirect_targets('echo "say \\"hi\\"" >> RG') == ["RG"]


def test_write_targets_evaluates_every_segment_and_strips_wrappers():
    assert write_targets("true; cp x RG") == ["RG"]
    assert write_targets("FOO=1 cp x RG") == ["RG"]
    assert write_targets("env rm -rf src") == ["src"]
    assert write_targets("command cp x RG") == ["RG"]
    assert write_targets("(cp x RG)") == ["RG"]


def test_write_targets_tee_dd_cp_directory_and_delete_forms():
    assert write_targets("echo x | tee RG /dev/null") == ["RG"]
    assert write_targets("tee -a RG /dev/null") == ["RG"]
    assert write_targets("dd if=x of=RG") == ["RG"]
    assert write_targets("cp x/role-guard.yaml /root/") == ["/root/role-guard.yaml"]
    assert write_targets("rm RG") == ["RG"]
    assert write_targets("unlink RG") == ["RG"]
    moved = write_targets("mv RG /tmp/q")
    assert "RG" in moved and "/tmp/q" in moved
    assert recursive_delete_targets("rm -rf /root/plugins/role-guard") == ["/root/plugins/role-guard"]
    assert recursive_delete_targets("rm -f RG") == []
    assert recursive_delete_targets("mv /root/plugins /tmp/q") == ["/root/plugins"]


def test_write_targets_sed_in_place_returns_all_files():
    assert write_targets("sed -i s/a/b/ a.py b.py") == ["a.py", "b.py"]
    assert write_targets("sed -i '' -e s/a/b/ f.py") == ["f.py"]
    assert write_targets("sed -n 1,5p f.py") == []


def test_strip_wrappers_keywords_grouping_and_exe():
    assert strip_wrappers(argv("FOO=1 env -i git push")) == ["git", "push"]
    assert strip_wrappers(argv("command git push")) == ["git", "push"]
    assert strip_wrappers(argv("time git push")) == ["git", "push"]
    assert strip_wrappers(argv("(git push)")) == ["git", "push"]
    assert strip_wrappers(argv("( git push )")) == ["git", "push"]
    assert strip_wrappers(argv("then git push")) == ["git", "push"]
    assert strip_wrappers(argv("if true")) == ["true"]
    assert strip_wrappers(argv("fi")) == []
    assert normalize_binary("git.exe") == "git"
    assert normalize_binary("/usr/bin/git.EXE") == "git"


def test_find_and_sed_mutation_detection():
    assert find_mutates(argv("find . -delete")) is True
    assert find_mutates(argv("find src -exec rm -rf {} +")) is True
    assert find_mutates(argv("find src -execdir rm {} +")) is True
    assert find_mutates(argv("find . -ok rm {} ;")) is True
    assert find_mutates(argv("find . -fprint out")) is True
    assert find_mutates(argv("find . -name '*.py'")) is False
    assert sed_script_writes(argv("sed -n 1,5p file")) is False
    assert sed_script_writes(argv("sed 's/foo/bar/' file")) is False
    assert sed_script_writes(argv("sed '1w out' file")) is True
    assert sed_script_writes(argv("sed '1e id' file")) is True
    assert sed_script_writes(argv("sed -n 's/a/b/w out' file")) is True
    assert sed_script_writes(argv("sed -n 's/a/b/e' file")) is True
    assert sed_script_writes(argv("sed '/x/Iw out' file")) is True
    assert sed_script_writes(argv("sed '/x/Mw out' file")) is True


def test_arithmetic_shift_is_not_a_heredoc():
    assert segments("echo $((1<<2))\ngit push") == ["echo $((1<<2))", "git push"]
    assert segments("((1<<2))\ngit push") == ["((1<<2))", "git push"]
    assert segments("echo $((1<<2))\necho x > RG") == ["echo $((1<<2))", "echo x > RG"]
    assert segments("cat <<EOF\nx\ngit push") == ["cat <<EOF", "x", "git push"]


def test_shell_heredoc_body_is_parsed_as_commands():
    assert segments("bash <<'EOF'\ngit push\nEOF") == ["bash <<'EOF'", "git push"]
    assert write_targets("sh <<'EOF'\ncp x RG\nEOF") == ["RG"]
    assert segments("cat <<'EOF'\ngit push\nEOF") == ["cat <<'EOF'"]


def test_sed_in_place_option_order_and_copy_destinations():
    assert sed_inplace(argv("sed -e s/a/b/ -i f")) is True
    assert sed_inplace(argv("sed s/a/b/ -i f")) is True
    assert sed_inplace(argv("sed -n 1,5p f")) is False
    assert write_targets("sed -e s/a/b/ -i RG") == ["RG"]
    assert copy_destination(argv("cp --target-directory=/tmp/dst x/RG")) == ["/tmp/dst/RG"]
    assert copy_destination(argv("cp x/RG y /root/")) == ["/root/RG", "/root/y"]


def test_double_paren_subshell_is_not_arithmetic_without_double_close():
    assert segments("((echo a); git push)") == ["((echo a)", "git push)"]
    assert segments("((echo a) && git push)") == ["((echo a)", "git push)"]
    assert segments("((echo a)\ngit push)") == ["((echo a)", "git push)"]
    assert segments("$((echo a); git push)") == ["$((echo a)", "git push)"]
    assert segments("((echo a); export HERMES_X=1)") == ["((echo a)", "export HERMES_X=1)"]
    assert write_targets("((echo a); echo x > RG)") == ["RG"]
    assert write_targets("$((echo a); echo x > RG)") == ["RG"]
    assert segments("echo $((1<<2))\ngit push") == ["echo $((1<<2))", "git push"]


def test_rsync_times_and_clustered_copy_target_options():
    assert copy_destination(argv("rsync -t src/role-guard.yaml /root/")) == ["/root/role-guard.yaml"]
    assert copy_destination(argv("cp -vt /root x/RG")) == ["/root/RG"]
    assert copy_destination(argv("cp -v -t /root x/RG")) == ["/root/RG"]


def test_sed_address_flags_on_either_address_detect_writes():
    assert sed_script_writes(argv("sed '/x/I,/y/w out' f")) is True
    assert sed_script_writes(argv("sed '1,/y/Iw out' f")) is True


def test_shell_heredoc_with_trailing_separator_is_parsed():
    assert "git push" in segments("bash <<'EOF' || exit 1\ngit push\nEOF")
    assert "git push" in segments("bash <<'EOF' && exit 1\ngit push\nEOF")
    assert "git push" in segments("bash <<'EOF'; exit 1\ngit push\nEOF")


def test_unclosed_double_parens_stay_linear():
    import time

    for command in ("echo " + "(" * 8000, "echo " + "$((" * 2000):
        start = time.monotonic()
        assert strip_comments(command)
        assert segments(command)
        assert write_targets(command) == []
        assert time.monotonic() - start < 1.0
    assert segments("# don't\n((1+2))\ngit push") == ["((1+2))", "git push"]
    assert segments("((echo a) # don't\n((1+2))\ngit push") == ["((echo a)", "((1+2))", "git push"]
    assert segments("cat <<'EOF'\ndon't\nEOF\n$((1<<2))\ngit push") == ["cat <<'EOF'", "$((1<<2))", "git push"]


def test_sed_relative_and_step_addresses_and_write_targets():
    for command in (
        "sed -n '1,+3w out' f",
        "sed -n '/x/,+1w out' f",
        "sed -n '2,~4w out' f",
        "sed -n '1, +3W out' f",
        "sed '1,+3e id' f",
    ):
        assert sed_script_writes(argv(command)) is True, command
    assert write_targets("sed -n '1,+3w out' f") == ["out"]
    assert write_targets("sed -n '/x/,+1w out' f") == ["out"]
    assert write_targets("sed -n '2,~4w out' f") == ["out"]
    assert write_targets("sed -n 'w /tmp/h/role-guard.yaml' f") == ["/tmp/h/role-guard.yaml"]
    assert write_targets("sed -n 's/a/b/gw /tmp/h/role-guard.yaml' f") == ["/tmp/h/role-guard.yaml"]


def test_strip_wrappers_handles_env_split_string_sudo_long_opts_and_timeout():
    for command in (
        "env -S 'git push'",
        "env -S'git push'",
        "env -iS 'git push'",
        "env --split-string 'git push'",
        "env --split-string='git push'",
        "env -S 'FOO=1 git push'",
        "sudo --user bob git push",
        "sudo --user=bob git push",
        "sudo --group wheel --chroot /tmp git push",
        "nice --adjustment 10 git push",
        "timeout 5 git push",
        "timeout -k 1 5 git push",
        "timeout --signal=TERM 5 git push",
        "gtimeout 5s git push",
    ):
        assert strip_wrappers(argv(command)) == ["git", "push"], command
