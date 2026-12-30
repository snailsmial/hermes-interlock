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
