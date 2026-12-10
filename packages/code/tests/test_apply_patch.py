"""apply_patch: diff helpers, param coercion and the three edit ops."""

import pytest
from ctx.code.tools.apply_patch import (
    ApplyPatchParams,
    ApplyPatchTool,
    CreateOp,
    InsertOp,
    ReplaceOp,
    format_diff_display,
    generate_diff,
    generate_diff_preview,
)
from pydantic import ValidationError


class TestGenerateDiff:
    def test_counts_added_removed(self):
        diff, added, removed = generate_diff("a\nb\nc\n", "a\nx\nc\n")
        assert added == 1
        assert removed == 1
        assert "-b" in diff and "+x" in diff

    def test_identical_is_empty(self):
        _diff, added, removed = generate_diff("same\n", "same\n")
        assert added == 0 and removed == 0


class TestDiffPreview:
    def test_marks_change_rows(self):
        rows = generate_diff_preview("one\ntwo\nthree\n", "one\nTWO\nthree\n")
        ops = {op for op, _ln, _t in rows}
        assert "+" in ops and "-" in ops

    def test_collapses_unchanged_runs(self):
        old = "\n".join(f"line{i}" for i in range(50))
        new = old.replace("line10", "CHANGED")
        rows = generate_diff_preview(old, new, context=2)
        markers = [r for r in rows if r[0] == "~"]
        assert markers, "long unchanged run should collapse to a ~ marker"


class TestFormatDiffDisplay:
    def test_colors_ops(self):
        diff, _, _ = generate_diff("a\n", "b\n")
        out = format_diff_display(diff)
        assert "[green]" in out and "[red]" in out


class TestParams:
    def test_discriminated_ops_validate_by_kind(self):
        params = ApplyPatchParams.model_validate(
            {
                "ops": [
                    {"op": "replace", "path": "a.py", "old_str": "x", "new_str": "y"},
                    {"op": "insert", "path": "a.py", "insert_line": 1, "new_str": "z"},
                    {"op": "create", "path": "b.py", "new_file_content": "hi\n"},
                ]
            }
        )
        assert isinstance(params.ops, list)
        assert isinstance(params.ops[0], ReplaceOp)
        assert isinstance(params.ops[1], InsertOp)
        assert isinstance(params.ops[2], CreateOp)
        assert params.ops[0].old_str == "x"
        assert params.ops[0].new_str == "y"

    def test_flat_pairs_are_rejected(self):
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate(
                {"ops": ["path", "a.py", "old_str", "x", "new_str", "y"]}
            )

    def test_flat_pairs_are_not_advertised_in_the_json_schema(self):
        schema = ApplyPatchParams.model_json_schema()["properties"]["ops"]
        assert not any(
            branch.get("type") == "array" and branch.get("items") == {"type": "string"}
            for branch in schema["anyOf"]
        )

    def test_incomplete_flat_pairs_are_rejected(self):
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate({"ops": ["path", "a.py", "old_str"]})

    def test_json_string_ops(self):
        params = ApplyPatchParams.model_validate(
            {"ops": '[{"op": "create", "path": "a.py", "new_file_content": "hi"}]'}
        )
        assert isinstance(params.ops, list)
        assert isinstance(params.ops[0], CreateOp)
        assert params.ops[0].new_file_content == "hi"

    def test_aliases_not_accepted(self):
        # The alias system is gone: guessed field names fail validation
        # (naming the missing canonical fields) instead of being rescued.
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate(
                {"ops": [{"op": "replace", "file_path": "a.py", "old": "x", "new": "y"}]}
            )

    def test_missing_discriminator_rejected(self):
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate(
                {"ops": [{"path": "a.py", "old_str": "x", "new_str": "y"}]}
            )

    def test_ops_schema_uses_anyof_not_oneof(self):
        # Several providers/gateways reject `oneOf` in tool schemas outright
        # (OpenAI strict mode, grammar-compiled routes); the union must
        # arrive as `anyOf` variants distinguished by the `op` const.
        import json

        schema = ApplyPatchParams.model_json_schema()
        rendered = json.dumps(schema)
        assert '"oneOf"' not in rendered
        assert '"anyOf"' in rendered
        assert '"discriminator"' not in rendered

    def test_fields_of_another_kind_rejected(self):
        # A create op carrying replace fields has no new_file_content: the
        # old flat shape silently overwrote the file here; now it fails.
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate(
                {"ops": [{"op": "create", "path": "a.py", "old_str": "x", "new_str": "y"}]}
            )


class TestExecute:
    @pytest.mark.asyncio
    async def test_create_file(self, tmp_path):
        tool = ApplyPatchTool()
        target = tmp_path / "new.py"
        result = await tool.execute(
            ApplyPatchParams.model_validate(
                {"ops": [{"op": "create", "path": str(target), "new_file_content": "print(1)\n"}]}
            )
        )
        assert result.success
        assert target.read_text() == "print(1)\n"
        assert result.file_changes and result.file_changes[0].added == 1

    @pytest.mark.asyncio
    async def test_flat_pairs_search_replace_rejected(self, tmp_path):
        target = tmp_path / "f.py"
        target.write_text("alpha\nbeta\n")
        with pytest.raises(ValidationError):
            ApplyPatchParams.model_validate(
                {"ops": ["path", str(target), "old_str", "beta", "new_str", "gamma"]}
            )
        assert target.read_text() == "alpha\nbeta\n"

    @pytest.mark.asyncio
    async def test_search_replace(self, tmp_path):
        target = tmp_path / "f.py"
        target.write_text("alpha\nbeta\n")
        tool = ApplyPatchTool()
        result = await tool.execute(
            ApplyPatchParams.model_validate(
                {
                    "ops": [
                        {
                            "op": "replace",
                            "path": str(target),
                            "old_str": "beta",
                            "new_str": "gamma",
                        }
                    ]
                }
            )
        )
        assert result.success
        assert target.read_text() == "alpha\ngamma\n"

    @pytest.mark.asyncio
    async def test_missing_search_fails(self, tmp_path):
        target = tmp_path / "f.py"
        target.write_text("alpha\n")
        tool = ApplyPatchTool()
        result = await tool.execute(
            ApplyPatchParams.model_validate(
                {
                    "ops": [
                        {"op": "replace", "path": str(target), "old_str": "nope", "new_str": "x"}
                    ]
                }
            )
        )
        assert not result.success
        assert "not found" in (result.result or "")

    @pytest.mark.asyncio
    async def test_insert_line(self, tmp_path):
        target = tmp_path / "f.py"
        target.write_text("one\nthree\n")
        tool = ApplyPatchTool()
        result = await tool.execute(
            ApplyPatchParams.model_validate(
                {
                    "ops": [
                        {"op": "insert", "path": str(target), "insert_line": 1, "new_str": "two"}
                    ]
                }
            )
        )
        assert result.success
        assert target.read_text() == "one\ntwo\nthree\n"

    @pytest.mark.asyncio
    async def test_empty_ops_fails(self):
        result = await ApplyPatchTool().execute(ApplyPatchParams(ops=[]))
        assert not result.success

    @pytest.mark.asyncio
    async def test_multiple_ops_one_file_one_diff(self, tmp_path):
        target = tmp_path / "f.py"
        target.write_text("a\nb\nc\n")
        tool = ApplyPatchTool()
        result = await tool.execute(
            ApplyPatchParams.model_validate(
                {
                    "ops": [
                        {"op": "replace", "path": str(target), "old_str": "a", "new_str": "A"},
                        {"op": "replace", "path": str(target), "old_str": "c", "new_str": "C"},
                    ]
                }
            )
        )
        assert result.success
        assert target.read_text() == "A\nb\nC\n"
        # One diff group for the file, not one per op.
        groups = (result.ui_data or {}).get("diff_groups", [])
        assert len(groups) == 1


class TestUnreadableOps:
    """A patch that arrives as broken text has to say so, in words it can use.

    The session that found this: the model sent `ops` as a string whose quotes
    did not balance (a triple-double opened, a triple-single closed), ctx threw
    it away during validation with "arguments failed validation", and the model
    retried the same shape twice. It could not see what was wrong, so it could
    not fix it.
    """

    # A triple-double opened, a triple-single closed: the shape it sent.
    BROKEN = '[{"old_str": ' + '"""' + "x" + "'''}" + "]"

    def test_python_triple_quotes_are_read(self):
        params = ApplyPatchParams.model_validate(
            {"ops": "[{'op': 'insert', 'path': 'a.py', 'insert_line': 0, 'new_str': '''three'''}]"}
        )
        assert isinstance(params.ops, list)
        assert isinstance(params.ops[0], InsertOp)
        assert params.ops[0].new_str == "three"

    def test_a_fenced_block_is_read(self):
        params = ApplyPatchParams.model_validate(
            {"ops": '```json\n[{"op": "create", "path": "a.py", "new_file_content": "hi"}]\n```'}
        )
        assert isinstance(params.ops, list)
        assert isinstance(params.ops[0], CreateOp)
        assert params.ops[0].new_file_content == "hi"

    def test_broken_text_survives_validation(self):
        params = ApplyPatchParams.model_validate({"ops": self.BROKEN})
        assert isinstance(params.ops, str)

    def test_format_call_does_not_crash_on_it(self):
        params = ApplyPatchParams.model_validate({"ops": self.BROKEN})
        assert ApplyPatchTool().format_call(params) == "unreadable ops"

    @pytest.mark.asyncio
    async def test_the_tool_explains_the_fix_instead_of_vanishing(self):
        params = ApplyPatchParams.model_validate({"ops": self.BROKEN})
        assert isinstance(params.ops, str)
        result = await ApplyPatchTool().execute(params)
        assert result.success is False
        text = str(result.result)
        assert "new_file_content" in text
        assert "old_str" in text
        assert "unbalanced" in text
