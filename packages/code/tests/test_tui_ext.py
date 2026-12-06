"""The TUI patch surface: seams, targets, block rows, and their disposers."""

from __future__ import annotations

import pytest
from ctx.code.tui import (  # noqa: F401
    blocks,
    ext,
    footer,
    panels,
    sidebar,
    splash,
    styles,
    swarm,
    usage_stats,
    width_policy,
)
from ctx.code.tui.viewport import Viewport


@pytest.fixture(autouse=True)
def _clean():
    ext.reset()
    yield
    ext.reset()


class TestSeams:
    def test_declared_seams_cover_the_frame(self):
        names = ext.slots()
        for expected in (
            "footer.hint_row",
            "footer.context_meter",
            "sidebar.rows",
            "panels.rule",
            "blocks.tool_row",
            "splash.paint",
            "styles.sheet",
            "width.resolve",
        ):
            assert expected in names

    def test_wrap_rewrites_and_disposer_restores(self):
        before = footer.context_meter(50, 100)
        dispose = ext.wrap("footer.context_meter", lambda _next: lambda *a, **k: "PATCHED")
        assert footer.context_meter(50, 100) == "PATCHED"
        assert footer.context_meter(50, 100) != before
        dispose()
        assert footer.context_meter(50, 100) == before

    def test_wrap_sees_the_next_callable(self):
        seen: list[int] = []

        def wrapper(nxt):
            def call(used, total, cells=footer.CONTEXT_CELLS):
                seen.append(used)
                return f"<{nxt(used, total)}>"

            return call

        ext.wrap("footer.context_meter", wrapper)
        out = footer.context_meter(25, 100)
        assert seen == [25]
        assert out.startswith("<") and out.endswith(">")

    def test_replace_drops_the_original(self):
        ext.replace("footer.compact_model", lambda model: "M")
        assert footer.compact_model("claude-sonnet-4") == "M"

    def test_observe_passes_the_value_through(self):
        seen: list[object] = []
        ext.observe("footer.compact_model", seen.append)
        out = footer.compact_model("claude-sonnet-4")
        assert seen == [out]

    def test_ops_stack_in_registration_order(self):
        ext.wrap("footer.compact_model", lambda _n: lambda _m: "a")
        ext.wrap("footer.compact_model", lambda nxt: lambda m: nxt(m) + "b")
        assert footer.compact_model("x") == "ab"

    def test_unknown_seam_is_refused_loudly(self):
        with pytest.raises(KeyError):
            ext.wrap("footer.no_such_seam", lambda nxt: nxt)

    def test_a_raising_patch_falls_back_to_the_original(self):
        before = footer.hint_row(
            cols=80,
            permission="",
            model="",
            effort="",
            context_used=0,
            context_total=None,
            workspace="/tmp",
        )

        def broken(_nxt):
            raise RuntimeError("plugin bug")

        ext.wrap("footer.hint_row", broken)
        after = footer.hint_row(
            cols=80,
            permission="",
            model="",
            effort="",
            context_used=0,
            context_total=None,
            workspace="/tmp",
        )
        assert after == before

    def test_every_op_bumps_generation(self):
        start = ext.generation
        dispose = ext.observe("footer.compact_model", lambda _v: None)
        assert ext.generation > start
        mid = ext.generation
        dispose()
        assert ext.generation > mid


class TestTargets:
    def test_patch_a_module_function_before_activate(self):
        original = footer._percent(0.42)
        dispose = ext.patch_attr("ctx.code.tui.footer:_percent", lambda _original: lambda r: "42%")
        ext.activate()
        assert footer._percent(0.42) == "42%"
        dispose()
        assert footer._percent(0.42) == original

    def test_patch_a_class_method(self):
        original = blocks.Welcome(version="1").rows(80)

        def shout(nxt):
            return lambda self, width: [line.upper() for line in nxt(self, width)]

        dispose = ext.patch_attr("ctx.code.tui.blocks:Welcome.rows", shout)
        ext.activate()
        patched = blocks.Welcome(version="1").rows(80)
        assert patched == [line.upper() for line in original]
        dispose()
        assert blocks.Welcome(version="1").rows(80) == original

    def test_patch_a_plain_value(self):
        original = footer.CONTEXT_CELLS
        dispose = ext.patch_attr("ctx.code.tui.footer:CONTEXT_CELLS", 4, kind="replace")
        ext.activate()
        assert footer.CONTEXT_CELLS == 4
        dispose()
        assert original == footer.CONTEXT_CELLS

    def test_after_activate_a_patch_applies_at_once(self):
        ext.activate()
        ext.patch_attr("ctx.code.tui.panels:_strip", lambda _n: lambda _t: "flat")
        assert panels._strip("\x1b[31mred\x1b[0m") == "flat"

    def test_target_must_name_a_module_and_attribute(self):
        with pytest.raises(KeyError):
            ext.patch_attr("ctx.code.tui.footer", lambda n: n)
        ext.activate()


class TestBlockRows:
    def test_transform_reaches_added_blocks(self):
        ext.wrap_block_rows(lambda _block, _width, rows: [f"+{row}" for row in rows])
        viewport = Viewport()
        viewport.add(blocks.Notice(topic="t", body="b"))
        rows = viewport.blocks[0].rows(40)
        assert rows and all(row.startswith("+") for row in rows)

    def test_a_transform_that_returns_none_leaves_rows_alone(self):
        ext.wrap_block_rows(lambda _block, _width, _rows: None)
        block = blocks.Notice(topic="t", body="b")
        plain = blocks.Notice(topic="t", body="b")
        viewport = Viewport()
        viewport.add(block)
        assert block.rows(40) == plain.rows(40)

    def test_disposer_restores_the_block(self):
        dispose = ext.wrap_block_rows(lambda _b, _w, rows: ["X"])
        viewport = Viewport()
        viewport.add(blocks.Notice(topic="t", body="b"))
        assert viewport.blocks[0].rows(40) == ["X"]
        dispose()
        assert viewport.blocks[0].rows(40) != ["X"]

    def test_block_op_applies_only_where_a_block_is_bound(self):
        ext.wrap_block_rows(lambda _b, _w, rows: ["X"])
        loose = blocks.Notice(topic="t", body="b")
        assert loose.rows(40) != ["X"]


class TestServiceRow:
    def test_row_publishes_the_service(self):
        provided: dict[str, object] = {}

        class FakeCtx:
            def provide(self, key, value):
                provided[key] = value
                return value

        ext.apply(FakeCtx(), {})
        service = provided["tui"]
        assert isinstance(service, ext.TuiService)
        service.replace("footer.compact_model", lambda _m: "S")
        assert footer.compact_model("x") == "S"
        assert "footer.hint_row" in service.slots

    def test_contributed_rows_are_added_once_each(self):
        from ctx.plugins.builtins import BUNDLES

        ext.contribute_rows()
        ext.contribute_rows()
        ids = [row.id for row in BUNDLES["tui"]]
        assert ids.count(ext.TUI_ROW_ID) == 1
        assert ids.count(ext.ADS_ROW_ID) == 1
        names = {row.id: row.name for row in BUNDLES["tui"]}
        assert names[ext.TUI_ROW_ID] == "ctx.code.tui.ext:PLUGIN"
        assert names[ext.ADS_ROW_ID] == "ctx.code.tui.ad:PLUGIN"


def test_sidebar_seam_is_patchable():
    ext.wrap("sidebar.cols", lambda _n: lambda cols, rows: 0)
    assert sidebar.sidebar_cols(200, 60) == 0
