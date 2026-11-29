"""The smoke loop's line check for a silent microphone, with canned lines (no program runs)."""

import smoke_loop


def test_a_quiet_second_is_fine():
    assert smoke_loop.listening_problem([], alive=True) is None
    assert smoke_loop.listening_problem([b'{"type":"user_speaking","on":true}\n'], True) is None


def test_heard_error_and_a_dead_program_are_problems():
    assert "heard" in smoke_loop.listening_problem([b'{"type":"heard","text":"x"}\n'], True)
    assert "error" in smoke_loop.listening_problem([b'{"type":"error","code":"x"}\n'], True)
    assert "ended" in smoke_loop.listening_problem([], alive=False)
    assert "not protocol" in smoke_loop.listening_problem([b"junk\n"], True)


def test_a_problem_never_repeats_the_heard_text():
    assert "secret" not in smoke_loop.listening_problem([b'{"type":"heard","text":"secret"}'], True)
