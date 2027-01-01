"""
Regression for heap corruption when `Context.parse_ir()` fails.

ROOT CAUSE:
`LLVMParseIRInContext` always takes ownership of the memory buffer it is given
and frees it before returning, also when parsing fails. The binding disposed
the buffer a second time on failure. That double free corrupted the heap and
terminated the interpreter for every invalid IR string (`0xc0000374` on
Windows, "double free or corruption" with glibc).

EXPECTED BEHAVIOUR:
A parse failure raises `LLVMParseError` with the message of the IR parser, and
the context stays usable.
"""

import llvm


INVALID = {
    "not IR at all": "garbage",
    "unknown value": "define i32 @f() {\n  ret i32 %x\n}\n",
    "type mismatch": "define i32 @f() {\n  ret void\n}\n",
    "empty function": "define void @f() {\n}\n",
}

VALID = "define i32 @f(i32 %x) {\n  %y = add i32 %x, 1\n  ret i32 %y\n}\n"


def expect_parse_error(ctx, source: str) -> str:
    try:
        with ctx.parse_ir(source):
            pass
    except llvm.LLVMParseError as exc:
        return str(exc)
    raise AssertionError("expected LLVMParseError")


def test_parse_ir_failure_raises_parse_error():
    with llvm.create_context() as ctx:
        for description, source in INVALID.items():
            message = expect_parse_error(ctx, source)
            assert message, description
            assert any(d.severity == "error" for d in ctx.diagnostics), description


def test_parse_ir_failure_reports_the_parser_message():
    with llvm.create_context() as ctx:
        message = expect_parse_error(ctx, INVALID["unknown value"])
        assert "%x" in message, message


def test_context_stays_usable_after_parse_failures():
    with llvm.create_context() as ctx:
        # Repeat to make heap corruption from a double free show up reliably.
        for _ in range(50):
            for source in INVALID.values():
                expect_parse_error(ctx, source)
            with ctx.parse_ir(VALID) as mod:
                fn = mod.get_function("f")
                assert fn is not None
                assert mod.verify(), mod.verification_error
                assert "add i32 %x, 1" in mod.to_string()


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
