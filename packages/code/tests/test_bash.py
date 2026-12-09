"""Bash tool: output sanitizing, truncation, and commands that never end."""

import asyncio
import os
import time

import pytest
from ctx.code.tools.bash import (
    MAX_OUTPUT_LINES,
    BashParams,
    BashTool,
    _sanitize_color_output,
    _sanitize_output,
    _truncate_tail,
)


class TestSanitize:
    def test_strips_ansi_and_control(self):
        raw = "\x1b[31mred\x1b[0m\r\nnext\x07bell"
        out = _sanitize_output(raw)
        assert "\x1b" not in out
        assert "\r" not in out
        assert "\x07" not in out
        assert "red" in out and "next" in out

    def test_color_output_keeps_sgr(self):
        raw = "\x1b[31mred\x1b[0m plain"
        out = _sanitize_color_output(raw)
        assert "\x1b[31m" in out
        assert "plain" in out

    def test_color_output_strips_non_sgr_escapes(self):
        raw = "\x1b[2Jclear\x1b[31mred"
        out = _sanitize_color_output(raw)
        assert "\x1b[2J" not in out
        assert "\x1b[31m" in out


class TestTruncateTail:
    def test_small_output_untouched(self):
        result = _truncate_tail("line1\nline2")
        assert not result.truncated
        assert result.content == "line1\nline2"

    def test_keeps_tail_lines(self):
        text = "\n".join(f"line{i}" for i in range(MAX_OUTPUT_LINES + 50))
        result = _truncate_tail(text)
        assert result.truncated
        assert "line0" not in result.content
        assert f"line{MAX_OUTPUT_LINES + 49}" in result.content
        assert result.lines_kept <= MAX_OUTPUT_LINES


class TestExecute:
    @pytest.mark.asyncio
    async def test_empty_command_fails(self):
        result = await BashTool().execute(BashParams(command="   "))
        assert not result.success

    @pytest.mark.asyncio
    async def test_runs_command(self):
        result = await BashTool().execute(BashParams(command="printf hello"))
        assert result.success
        assert "hello" in (result.result or "")

    @pytest.mark.asyncio
    async def test_cwd_runs_the_command_in_that_directory(self, tmp_path):
        result = await BashTool().execute(BashParams(command="pwd", wait_ms=0, cwd=str(tmp_path)))
        assert result.success
        assert result.result is not None
        assert os.path.realpath(str(tmp_path)) in result.result

    @pytest.mark.asyncio
    async def test_a_missing_cwd_is_refused(self):
        result = await BashTool().execute(BashParams(command="pwd", wait_ms=0, cwd="/no/such/dir"))
        assert not result.success
        assert "does not exist" in (result.result or "")

    @pytest.mark.asyncio
    async def test_pipeline_output_does_not_stall_command_completion(self):
        chunks = []
        result = await BashTool().execute(
            BashParams(command="printf hello | cat", wait_ms=0), on_output=chunks.append
        )
        assert result.success
        assert "hello" in "".join(chunks)

    @pytest.mark.asyncio
    async def test_nonzero_exit_fails(self):
        result = await BashTool().execute(BashParams(command="exit 3"))
        assert not result.success
        assert "3" in (result.ui_summary or "")


class TestNotStuck:
    """A command that leaves something behind must not freeze the transcript.

    asyncio's ``Process.wait()`` resolves only once every pipe is closed, so a
    background child holding stdout keeps it -- and the turn -- waiting on the
    pipes. These pin the behaviour that replaced it.
    """

    @pytest.mark.asyncio
    async def test_a_background_child_does_not_hold_up_the_call(self):
        started = time.monotonic()
        result = await BashTool().execute(BashParams(command="sleep 60 & echo up", wait_ms=0))
        assert time.monotonic() - started < 5
        assert result.success
        assert "up" in (result.result or "")

    @pytest.mark.asyncio
    async def test_the_background_child_is_killed_with_the_call(self, tmp_path):
        pidfile = tmp_path / "pid"
        await BashTool().execute(
            BashParams(command=f"sleep 60 & echo $! > {pidfile}; echo up", wait_ms=0)
        )
        pid = int(pidfile.read_text().strip())
        for _ in range(50):
            if not os.path.exists(f"/proc/{pid}"):
                break
            await asyncio.sleep(0.02)
        assert not os.path.exists(f"/proc/{pid}")

    @pytest.mark.asyncio
    async def test_one_long_line_is_output_not_an_error(self):
        # Over the reader's 64 KiB line default: minified JSON, a base64 blob.
        result = await BashTool().execute(
            BashParams(command="head -c 200000 /dev/zero | tr '\\0' a", wait_ms=0)
        )
        assert result.success
        assert "Separator is not found" not in (result.ui_summary or "")
        assert len(result.result or "") > 1000

    def test_no_timeout_field_default_wait_is_30s(self):
        schema = BashParams.model_json_schema()
        assert "timeout" not in schema["properties"]
        assert schema["properties"]["wait_ms"]["default"] == 30_000
        assert BashParams(command="echo hi").wait_ms == 30_000

    @pytest.mark.asyncio
    async def test_no_timeout_a_long_foreground_command_completes(self):
        result = await BashTool().execute(BashParams(command="sleep 2; echo done", wait_ms=0))
        assert result.success
        assert "done" in (result.result or "")

    @pytest.mark.asyncio
    async def test_escape_aborts_a_running_command(self):
        cancel = asyncio.Event()

        async def press() -> None:
            await asyncio.sleep(0.2)
            cancel.set()

        task = asyncio.create_task(press())
        assert task
        started = time.monotonic()
        result = await BashTool().execute(
            BashParams(command="sleep 60", wait_ms=0), cancel_event=cancel
        )
        assert time.monotonic() - started < 3
        assert not result.success
        assert "aborted" in (result.ui_summary or "")
