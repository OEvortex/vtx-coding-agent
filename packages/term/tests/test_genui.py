"""Generative UI: streaming parse, evaluation, terminal rows, keyboard runtime."""

from pathlib import Path

import ctx.term as term
from ctx.term import genui

STEPPER = (
    "root = Card([title, stepper, list, copy])\n$guests = 4\n$got = []\ntitle = "
    'Title("Pasta night for " + @Plural($guests, "guest"), "lg")\nstepper = '
    'Row([IconButton("minus", @Set($guests, @Clamp($guests - 1, 1, 20)), "Fewer"), '
    'Text($guests + "", "lg", null, "semibold"), IconButton("plus", @Set($guests, '
    '@Clamp($guests + 1, 1, 20)), "More")], 3)\nlines = @Each(base, "i", {name: '
    'i.name, qty: @Round(i.qty * $guests / 4) + i.unit})\nlist = Col(@Each(lines, "l", '
    'Pressable([Row([Text(@Includes($got, l.name) ? "[x] " : "[ ] ", "sm"), '
    'Text(l.qty + " " + l.name, "sm", null, null, false, @Includes($got, l.name))], '
    "2)], @Set($got, @Toggle($got, l.name)), @Includes($got, l.name), 2)), 1)\ncopy = "
    'Button("Copy list", @CopyToClipboard(@Join(@Each(lines, "l", "- " + l.qty + " " '
    '+ l.name), "\\n")), "outline", null, "sm", "copy")\nbase = [{name: "spaghetti", '
    'qty: 400, unit: " g"}, {name: "tomatoes", qty: 6, unit: ""}, {name: "parmesan", '
    'qty: 80, unit: " g"}]'
)

SAVINGS = """root = Card([head, total, slider, reset])
$initial = 10000
$years = 30
$rate = 5
head = Title("Retirement savings", "lg")
total = Title(@Format($initial * @Pow(1 + $rate / 100, $years), "currency", 0), "xl")
slider = Slider($years, 1, 50, 1, "Years")
reset = Button("Reset", @Reset($years, $initial), "ghost")"""


def plain(rows):
    return term.ansi.strip_ansi("\n".join(rows))


class TestStreaming:
    def test_partial_lines_render_and_complete(self):
        ui = genui.GenUI()
        # root + declarations + a truncated title line: shell renders, no crash.
        ui.feed('root = Col([title, body])\n$guests = 4\ntitle = Title("Pasta for " + $guests)\n')
        rows = ui.render(60, streaming=True)
        assert rows
        assert not ui.is_complete  # body undefined / more coming
        ui.feed('body = Text("qty " + @Round(400 * $guests / 4) + " g")\n')
        rows = ui.render(60)
        assert "400 g" in plain(rows)
        assert ui.is_complete

    def test_half_written_last_line_is_skipped(self):
        ui = genui.GenUI('root = Title(name)\nname = Text("unterminated')
        rows = ui.render(40, streaming=True)
        assert rows == []
        assert ui.errors  # recorded, not fatal
        ui.feed('")\n')
        assert "unterminated" in plain(ui.render(40))
        assert ui.is_complete

    def test_references_may_precede_definitions(self):
        # Hoisting: root is first, data last (the streaming order).
        rows = genui.render(STEPPER, 70)
        text = plain(rows)
        assert "Pasta night for 4 guests" in text
        assert "400 g spaghetti" in text
        assert term.ansi.width(text.splitlines()[0]) <= 70


class TestStateAndKeys:
    def test_slider_arrow_updates_computed_kpi(self):
        ui = genui.GenUI(SAVINGS)
        before = plain(ui.render(60, interactive=True))
        assert "$43,219" in before
        # Focus order: Slider is the first focusable.
        assert ui.focusables[0].kind == "slider"
        assert ui.handle_key("right") is True
        after = plain(ui.render(60))
        assert "$45,380" in after  # 31 years

    def test_reset_button_restores_defaults(self):
        ui = genui.GenUI(SAVINGS)
        ui.render(60, interactive=True)
        ui.handle_key("tab")  # slider -> reset button
        assert ui.focusables[ui.focus_index].kind == "button"
        ui.handle_key("right")
        ui.handle_key("enter")
        assert ui.state["years"] == 30
        assert "$43,219" in plain(ui.render(60))

    def test_pressable_enter_toggles_checklist(self):
        ui = genui.GenUI(STEPPER)
        ui.render(70, interactive=True)
        pressables = [i for i, f in enumerate(ui.focusables) if f.kind == "pressable"]
        assert len(pressables) == 3
        ui.focus_index = pressables[0]
        ui.handle_key("enter")
        assert ui.state["got"] == ["spaghetti"]
        text = plain(ui.render(70))
        assert "[x]" in text and "400 g spaghetti" in text

    def test_stepper_buttons_change_state(self):
        ui = genui.GenUI(STEPPER)
        ui.render(70, interactive=True)
        plus = ui.focusables[1]
        assert plus.kind == "button"
        ui.focus_index = 1
        ui.handle_key("enter")
        assert ui.state["guests"] == 5
        assert "Pasta night for 5 guests" in plain(ui.render(70))

    def test_copy_action_drains(self):
        ui = genui.GenUI(STEPPER)
        ui.render(70, interactive=True)
        copy_idx = next(i for i, f in enumerate(ui.focusables) if f.label == "Copy list")
        ui.focus_index = copy_idx
        ui.handle_key("enter")
        actions = ui.drain_actions()
        assert actions and actions[0]["kind"] == "copy"
        assert "- 400 g spaghetti" in actions[0]["text"]
        assert ui.drain_actions() == []

    def test_to_assistant_default_button(self):
        src = 'root = Button("Tell me more")'
        ui = genui.GenUI(src)
        ui.render(40, interactive=True)
        ui.handle_key("enter")
        assert ui.drain_actions() == [
            {"kind": "assistant", "text": "Tell me more", "context": None}
        ]

    def test_segmented_and_input_keys(self):
        src = """root = Col([seg, name])
$view = "Week"
$name = ""
seg = SegmentedControl($view, ["Day", "Week", "Month"])
name = Input($name, "Name", "text", "who")"""
        ui = genui.GenUI(src)
        ui.render(50, interactive=True)
        assert ui.handle_key("right") is True
        assert ui.state["view"] == "Month"
        assert "[Month]" in plain(ui.render(50))
        ui.handle_key("tab")
        for ch in "sam":
            assert ui.handle_key(ch) is True
        assert ui.state["name"] == "sam"
        assert "sam" in plain(ui.render(50))

    def test_keys_without_focusables_are_not_consumed(self):
        ui = genui.GenUI('root = Title("static")')
        ui.render(40, interactive=True)
        assert ui.handle_key("tab") is False
        assert ui.handle_key("x") is False


class TestComponents:
    def test_table_and_chart_rows(self):
        src = """root = Col([t, c])
t = Table(["Plan", "Price"], [["Basic", "$9"], ["Pro", "$29"]])
c = Chart("bar", data, "month", ["revenue"])
data = [{month: "Jan", revenue: 10}, {month: "Feb", revenue: 30}, {month: "Mar", revenue: 20}]"""
        text = plain(genui.render(src, 60))
        assert "Basic" in text and "$29" in text
        assert "Feb" in text and "█" in text and "30" in text

    def test_pie_chart_proportions(self):
        src = """root = Chart("donut", data, "kind", ["value"])
data = [{kind: "A", value: 3}, {kind: "B", value: 1}]"""
        text = plain(genui.render(src, 50))
        assert "A · 3 (75%)" in text
        assert "B · 1 (25%)" in text

    def test_checkbox_radio_select(self):
        src = """root = Col([done, pick, choice])
$done = false
$pick = "b"
$choice = "x"
done = Checkbox($done, "Ship it")
pick = RadioGroup($pick, [{value: "a", label: "Alpha"}, {value: "b", label: "Beta"}], "Pick")
choice = Select($choice, ["x", "y"], "Letter")"""
        ui = genui.GenUI(src)
        text = plain(ui.render(50, interactive=True))
        assert "[ ] Ship it" in text
        assert "◉ Beta" in text
        ui.handle_key("enter")  # checkbox is first focusable
        assert ui.state["done"] is True
        ui.handle_key("tab")
        ui.handle_key("down")
        assert ui.state["pick"] == "a"

    def test_unsupported_components_degrade(self):
        src = """root = Col([m, img, draw, vid])
m = Map([MapMarker("A", 1, 2), MapMarker("B", 3, 4)], true)
img = SearchImage("Golden Gate")
draw = Svg([Rect(0, 0, 10, 10)], "0 0 100 100", "a square")
vid = YouTube("abc123", "Demo")"""
        text = plain(genui.render(src, 60))
        assert "1. A (1, 2)" in text
        assert "[image: Golden Gate]" in text
        assert "[drawing: a square]" in text
        assert "[video: Demo]" in text

    def test_unknown_component_and_function_do_not_crash(self):
        src = """root = Col([a, b])
a = Text("value " + @Nope(1))
b = Wibble("fallback text")"""
        text = plain(genui.render(src, 50))
        assert "fallback text" in text

    def test_box_pixel_height_is_not_terminal_rows(self):
        # height is pixels on the web (64px), never 64 terminal rows.
        src = 'root = Box([Text("hi")], null, null, null, null, null, null, 96, 64)'
        rows = genui.render(src, 40)
        assert len(rows) <= 6
        assert "hi" in plain(rows)

    def test_empty_box_is_a_progress_bar(self):
        src = (
            'root = Box([Box([], null, null, null, "chart2", "full", null, "50%", 6)], '
            'null, null, null, "border", "full", null, "100%", 6)'
        )
        text = plain(genui.render(src, 40))
        assert "█" in text

    def test_divide_by_zero_is_null_not_crash(self):
        src = 'root = Text("x" + @Default(1 / 0, 7))'
        assert "x7" in plain(genui.render(src, 40))


class TestFunctions:
    def test_data_functions(self):
        src = """root = Col([a, b, c, d])
rows = [{r: "N", amt: 10}, {r: "S", amt: 30}, {r: "N", amt: 20}]
a = Text("total " + @Sum(rows.amt))
b = Text("by-region " + @Join(@Each(@GroupBy(rows, "r", "amt"), "g", g.key + "=" + g.value), ","))
c = Text("top " + @Top(rows, "amt", 1)[0].r)
d = Text("split " + @Join(@Allocate(100, [1, 1, 1]), ","))"""
        text = plain(genui.render(src, 70))
        assert "total 60" in text
        assert "N=30" in text and "S=30" in text
        assert "top S" in text
        assert "33.34,33.33,33.33" in text

    def test_each_template_can_rereference_definitions(self):
        # A def first resolved as @Each's list must still resolve inside
        # the template (the evaluator cache used to null it out).
        src = """root = Text(@Join(@Each(rows, "r", r.v + @Sum(rows.v)), ","))
rows = [{v: 1}, {v: 2}]"""
        assert "4,5" in plain(genui.render(src, 40))

    def test_indexed_rows_inside_each(self):
        src = """root = Text(@Join(@Each(@Range(0, 2), "i", rows[i * 2].v), ","))
rows = [{v: "a"}, {v: "b"}, {v: "c"}, {v: "d"}]"""
        assert "a,c" in plain(genui.render(src, 40))

    def test_text_markdown_inline(self):
        rows = genui.render(
            'root = Text("**bold** and `code` and [link](https://example.com)")', 60
        )
        text = plain(rows)
        assert "bold" in text and "**" not in text and "`" not in text
        assert "link" in text
        assert any("\x1b[1m" in row for row in rows)  # the bold survived as SGR

    def test_format_and_dates(self):
        src = """root = Col([a, b])
a = Text(@Format(1234567, "compact", 1) + " " + @Format(45, "percent"))
b = Text(@FormatDate(@AddDays("2026-10-09", 2), "iso"))"""
        text = plain(genui.render(src, 50))
        assert "1.2M" in text and "45%" in text and "2026-10-11" in text


class TestMouse:
    def test_parse_mouse_event(self):
        assert genui.parse_mouse_event("mouse:wheelup:10:5") == ("wheelup", 4, 9)
        assert genui.parse_mouse_event("mouse:left:1:1") == ("left", 0, 0)
        assert genui.parse_mouse_event("tab") is None
        assert genui.parse_mouse_event("mouse:left:x:y") is None

    def test_slider_click_and_drag_by_column(self):
        ui = genui.GenUI(SAVINGS)
        ui.render(60, interactive=True)
        slider = ui.focusables[0]
        assert slider.kind == "slider"
        start, width = slider.track
        row = slider.rect_row + slider.rect_height - 1  # the track row
        assert ui.handle_mouse("left", row, start) is True
        assert ui.state["years"] == 1
        assert ui.handle_mouse("move", row, start + width - 1) is True
        assert ui.state["years"] == 50
        assert ui.handle_mouse("release", row, start) is False
        # a later move (not dragging) only hovers
        ui.handle_mouse("left", row, start)
        assert ui.state["years"] == 1

    def test_segmented_radio_checkbox_and_button_clicks(self):
        src = """root = Col([seg, radio, check, ask])
$view = "Week"
$pick = "a"
$done = false
seg = SegmentedControl($view, ["Day", "Week", "Month"])
radio = RadioGroup($pick, [{value: "a", label: "Alpha"}, {value: "b", label: "Beta"}], "Pick")
check = Checkbox($done, "Ship it")
ask = Button("Tell me more")"""
        ui = genui.GenUI(src)
        ui.render(50, interactive=True)
        seg, radio, check, _ask = ui.focusables
        col_start, _col_end, _value = seg.segments[2]
        assert ui.handle_mouse("left", seg.rect_row, col_start) is True
        assert ui.state["view"] == "Month"
        beta_row = radio.option_rows[1][0]
        assert ui.handle_mouse("left", beta_row, radio.rect_col + 1) is True
        assert ui.state["pick"] == "b"
        assert ui.handle_mouse("left", check.rect_row, check.rect_col) is True
        assert ui.state["done"] is True
        ask = ui.focusables[3]
        assert ui.handle_mouse("left", ask.rect_row, ask.rect_col + 2) is True
        assert ui.drain_actions()[0]["text"] == "Tell me more"

    def test_hover_and_wheel(self):
        ui = genui.GenUI(SAVINGS)
        ui.render(60, interactive=True)
        slider = ui.focusables[0]
        row = slider.rect_row
        assert ui.handle_mouse("move", row, slider.rect_col + 2) is True
        assert ui.handle_mouse("move", row, slider.rect_col + 2) is False
        assert ui.handle_mouse("wheelup", row, slider.rect_col + 2) is True
        assert ui.state["years"] == 31
        assert ui.handle_mouse("wheeldown", row, slider.rect_col + 2) is True
        assert ui.state["years"] == 30
        assert ui.handle_mouse("left", 0, 0) is False  # the card border: no widget

    def test_render_cache_reuses_rows_until_state_changes(self):
        # @Random makes every fresh evaluation (almost surely) differ, so
        # identical rows prove the cache served the second render; a state
        # change must miss the cache and re-render.
        ui = genui.GenUI('root = Text(@Random(0, 1000000, true) + "")')
        assert ui.render(40) == ui.render(40)
        other = genui.GenUI('root = Text($n + "")\n$n = 1')
        assert "1" in plain(other.render(40))
        other.state["n"] = 2
        assert "2" in plain(other.render(40))

    def test_checkbox_label_survives_a_row(self):
        src = """root = Row([Checkbox($done, "Show assumptions"), Spacer(), Badge("new", "info")])
$done = true"""
        text = plain(genui.render(src, 60))
        assert "[x] Show assumptions" in text

    def test_select_click_focuses_then_picks_expanded_option(self):
        src = """root = Select($choice, ["x", "y"], "Letter")
$choice = "x\""""
        ui = genui.GenUI(src)
        ui.render(40, interactive=True)
        select = ui.focusables[0]
        # first click focuses + cycles to y and reveals the options row
        assert ui.handle_mouse("left", select.rect_row, select.rect_col) is True
        assert ui.state["choice"] == "y"
        ui.render(40, interactive=True)
        select = ui.focusables[0]
        assert select.segments
        start, _end, _value = select.segments[0]
        options_row = select.rect_row + select.rect_height - 1
        assert ui.handle_mouse("left", options_row, start) is True
        assert ui.state["choice"] == "x"


class TestSegmentsAndPrompt:
    def test_extract_mixed_and_streaming(self):
        reply = 'Intro text\n\n```genui\nroot = Title("Hi")\n```\n\nDone.\n'
        segments = genui.extract_segments(reply)
        assert [s.kind for s in segments] == ["text", "genui", "text"]
        assert segments[1].text == 'root = Title("Hi")'
        assert segments[1].closed is True
        open_reply = 'Intro\n```genui\nroot = Title("Hi")\nbody = Text("x'
        segments = genui.extract_segments(open_reply)
        assert segments[-1].kind == "genui"
        assert segments[-1].closed is False

    def test_plain_code_fence_stays_text(self):
        segments = genui.extract_segments("```python\nx = 1\n```")
        assert segments == [genui.Segment("text", "```python\nx = 1\n```")]

    def test_system_prompt_advertises_supported_catalog(self):
        prompt = genui.system_prompt()
        assert "root" in prompt and "Slider(" in prompt and "Table(" in prompt
        assert "HtmlView" not in prompt and "SearchImage" not in prompt
        assert "80" in prompt
        fence = genui.fence_prompt()
        # Fence mode must carry the catalog itself: the model only sees this.
        assert "Slider(" in fence and "@ToAssistant" in fence and "```genui" in fence

    def test_prompt_file_matches_system_prompt(self):
        # docs/genui-prompt.md is the copy-paste prompt for other projects;
        # everything below its COPY marker must be system_prompt() verbatim.
        path = Path(__file__).resolve().parents[1] / "docs" / "genui-prompt.md"
        below = path.read_text().split("<!-- COPY BELOW THIS LINE -->\n", 1)[1]
        assert below == genui.system_prompt()

    def test_lazy_public_api(self):
        assert term.genui.render('root = Title("Hi")', 20)
        assert term.genui.GenUI('root = Title("Hi")').is_complete
