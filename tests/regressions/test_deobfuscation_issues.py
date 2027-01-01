"""
Regressions for API gaps found while building a binary lifter/deobfuscator
(see DEOBFUSCATION_ISSUES.md, issues 2, 3, 4 and 7).

- Equality: `value == None` and comparisons between unrelated wrapper types
  raised TypeError instead of evaluating to False. A BasicBlock and the Value
  that refers to it (e.g. a branch label operand) are the same LLVM object, so
  they compare equal.
- Mutators: `set_arg_operand`, `set_incoming_value` and `replace_incoming` were
  missing, forcing users to know LLVM's operand layout or rebuild PHIs by hand.
- Attributes: `attributes.add("some-string-attribute")` failed without
  mentioning `add_string`.
- Calling conventions: `Builder.call(fn, args)` ignored the calling convention
  of the callee, which silently produces undefined behaviour for e.g. stdcall.
"""

import llvm


def expect_assertion_error(action, expected: str):
    try:
        action()
    except llvm.LLVMAssertionError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMAssertionError")


def expect_memory_error(action, expected: str):
    try:
        action()
    except llvm.LLVMMemoryError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError("expected LLVMMemoryError")


DIAMOND = """
define i32 @f(i1 %c) {
entry:
  br i1 %c, label %then, label %else
then:
  br label %merge
else:
  br label %merge
merge:
  %p = phi i32 [ 1, %then ], [ 2, %else ]
  ret i32 %p
}
"""


def diamond(mod):
    fn = mod.get_function("f")
    assert fn is not None
    blocks = {bb.name: bb for bb in fn.basic_blocks}
    phi = blocks["merge"].first_instruction
    assert phi is not None
    return fn, blocks, phi


# =============================================================================
# Issue 2: equality
# =============================================================================


def test_eq_with_none_and_unrelated_types_is_false():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn, blocks, phi = diamond(mod)
        bb = blocks["merge"]
        use = phi.uses[0]
        md = ctx.md_string("x")
        for obj in (phi, bb, fn, ctx.types.i32, mod, use, md, ctx.types):
            assert not (obj == None)  # noqa: E711
            assert obj != None  # noqa: E711
            assert not (obj == 1)
            assert obj != "text"
            assert obj not in [None, 3, "text"]
            assert obj in [None, obj]
        assert phi != ctx.types.i32
        assert ctx.types.i32 != phi
        assert bb != mod


def test_eq_between_same_types_still_works():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn, blocks, phi = diamond(mod)
        again = blocks["merge"].first_instruction
        assert phi == again and not (phi != again)
        assert phi != blocks["merge"].terminator
        assert fn == mod.get_function("f")
        assert blocks["then"] != blocks["else"]
        assert ctx.types.i32 == ctx.types.i32
        assert ctx.types.i32 != ctx.types.i64


def test_basic_block_equals_the_value_referring_to_it():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn, blocks, phi = diamond(mod)
        term = blocks["entry"].terminator
        assert term is not None
        # Operands of a conditional branch are [cond, false, true].
        else_value, then_value = term.get_operand(1), term.get_operand(2)
        assert then_value == blocks["then"] and blocks["then"] == then_value
        assert else_value == blocks["else"] and blocks["else"] == else_value
        assert then_value != blocks["else"] and blocks["else"] != then_value
        assert not (then_value == blocks["else"])
        assert blocks["then"].as_value() == blocks["then"]
        # Equal objects hash equally, so they are interchangeable as dict keys.
        assert hash(then_value) == hash(blocks["then"])
        assert {blocks["then"]: "then"}[then_value] == "then"
        assert then_value in term.successors
        assert phi != blocks["merge"]


# =============================================================================
# Issue 3: call and PHI mutators
# =============================================================================


def test_set_arg_operand():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
declare i32 @callee(i32, ptr)
declare i32 @printf(ptr, ...)

define i32 @f(i32 %x, ptr %p) {
entry:
  %r = call i32 @callee(i32 %x, ptr %p)
  %v = call i32 (ptr, ...) @printf(ptr %p, i32 %x)
  ret i32 %r
}
"""
    ) as mod:
        i32, i64 = ctx.types.i32, ctx.types.i64
        fn = mod.get_function("f")
        assert fn is not None
        call = fn.entry_block.first_instruction
        assert call is not None
        vararg_call = call.next_instruction
        assert vararg_call is not None

        call.set_arg_operand(0, i32.constant(7))
        assert call.get_arg_operand(0).const_zext_value == 7
        assert "call i32 @callee(i32 7, ptr %p)" in str(call)
        assert call.called_value.name == "callee"

        # Variadic arguments may change type, fixed ones may not.
        vararg_call.set_arg_operand(1, i64.constant(9))
        assert "@printf(ptr %p, i64 9)" in str(vararg_call)

        before = mod.to_string()
        expect_assertion_error(
            lambda: call.set_arg_operand(0, i64.constant(7)), "to have type i32"
        )
        expect_assertion_error(
            lambda: vararg_call.set_arg_operand(0, i32.constant(1)), "to have type ptr"
        )
        expect_assertion_error(
            lambda: call.set_arg_operand(2, i32.constant(7)), "num_arg_operands=2"
        )
        ret = fn.entry_block.terminator
        assert ret is not None
        expect_assertion_error(
            lambda: ret.set_arg_operand(0, i32.constant(7)), "set_arg_operand requires"
        )
        assert mod.to_string() == before
        assert mod.verify(), mod.verification_error


def test_set_incoming_value():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        i32, i64 = ctx.types.i32, ctx.types.i64
        fn, blocks, phi = diamond(mod)

        phi.set_incoming_value(1, i32.constant(42))
        assert phi.get_incoming_value(1).const_zext_value == 42
        assert phi.get_incoming_block(1) == blocks["else"]
        assert "phi i32 [ 1, %then ], [ 42, %else ]" in str(phi)

        before = mod.to_string()
        expect_assertion_error(
            lambda: phi.set_incoming_value(1, i64.constant(42)), "type mismatch"
        )
        expect_assertion_error(
            lambda: phi.set_incoming_value(2, i32.constant(42)), "num_incoming=2"
        )
        term = blocks["merge"].terminator
        assert term is not None
        expect_assertion_error(
            lambda: term.set_incoming_value(0, i32.constant(1)),
            "set_incoming_value requires",
        )
        assert mod.to_string() == before
        assert mod.verify(), mod.verification_error


def test_replace_incoming_removes_an_edge():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        fn, blocks, phi = diamond(mod)
        ret = blocks["merge"].terminator
        assert ret is not None

        # Fold `br i1 %c, %then, %else` to `br %then` and drop the dead edge.
        branch = blocks["entry"].terminator
        assert branch is not None
        branch.erase_from_parent()
        with blocks["entry"].create_builder() as b:
            b.br(blocks["then"])

        new_phi = phi.replace_incoming(
            [(v, bb) for v, bb in phi.incoming if bb != blocks["else"]]
        )
        # Only now is the block unreferenced and safe to erase.
        blocks["else"].erase_from_parent()

        assert new_phi.name == "p"
        assert new_phi.num_incoming == 1
        assert new_phi.get_incoming_block(0) == blocks["then"]
        assert ret.get_operand(0) == new_phi
        assert blocks["merge"].first_instruction == new_phi
        # The old PHI no longer exists.
        expect_memory_error(lambda: phi.name, "null")
        assert mod.verify(), mod.verification_error
        assert "%p = phi i32 [ 1, %then ]" in mod.to_string()


def test_replace_incoming_retargets_a_block():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        i32 = ctx.types.i32
        fn, blocks, phi = diamond(mod)

        # Route the `else -> merge` edge through a new block.
        split = fn.append_basic_block("split")
        else_term = blocks["else"].terminator
        assert else_term is not None
        else_term.erase_from_parent()
        with blocks["else"].create_builder() as b:
            b.br(split)
        with split.create_builder() as b:
            b.br(blocks["merge"])

        new_phi = phi.replace_incoming(
            [(v, split if bb == blocks["else"] else bb) for v, bb in phi.incoming]
        )
        assert [bb.name for _, bb in new_phi.incoming] == ["then", "split"]
        assert [v.const_zext_value for v, _ in new_phi.incoming] == [1, 2]
        assert mod.verify(), mod.verification_error

        # Entries can also be added or reordered.
        newer = new_phi.replace_incoming(
            [(i32.constant(5), split), (i32.constant(6), blocks["then"])]
        )
        assert "%p = phi i32 [ 5, %split ], [ 6, %then ]" in mod.to_string()
        assert newer.name == "p"
        assert mod.verify(), mod.verification_error


def test_replace_incoming_keeps_self_references_and_position():
    with llvm.create_context() as ctx, ctx.parse_ir(
        """
define i32 @f(i32 %n) {
entry:
  br label %loop
loop:
  %a = phi i32 [ 0, %entry ], [ %a, %loop ]
  %i = phi i32 [ 0, %entry ], [ %next, %loop ]
  %next = add i32 %i, 1
  %done = icmp eq i32 %next, %n
  br i1 %done, label %exit, label %loop
exit:
  ret i32 %a
}
"""
    ) as mod:
        fn = mod.get_function("f")
        assert fn is not None
        loop = {bb.name: bb for bb in fn.basic_blocks}["loop"]
        a = loop.first_instruction
        assert a is not None

        new_a = a.replace_incoming(list(reversed(a.incoming)))

        assert new_a.name == "a"
        # The self-reference now points at the new PHI, not at the erased one.
        assert new_a.get_incoming_value(0) == new_a
        assert loop.first_instruction == new_a
        text = mod.to_string()
        assert "%a = phi i32 [ %a, %loop ], [ 0, %entry ]" in text
        assert text.index("%a = phi") < text.index("%i = phi")
        assert mod.verify(), mod.verification_error


def test_replace_incoming_validates_before_mutating():
    with llvm.create_context() as ctx, ctx.parse_ir(DIAMOND) as mod:
        i32, i64 = ctx.types.i32, ctx.types.i64
        fn, blocks, phi = diamond(mod)
        before = mod.to_string()

        expect_assertion_error(
            lambda: phi.replace_incoming(
                [(i32.constant(1), blocks["then"]), (i64.constant(2), blocks["else"])]
            ),
            "type mismatch",
        )
        term = blocks["merge"].terminator
        assert term is not None
        expect_assertion_error(
            lambda: term.replace_incoming([]), "replace_incoming requires"
        )
        with llvm.create_context() as other:
            expect_assertion_error(
                lambda: phi.replace_incoming(
                    [(other.types.i32.constant(1), blocks["then"])]
                ),
                "same context",
            )

        # Nothing changed and the original PHI is still usable.
        assert mod.to_string() == before
        assert phi.name == "p" and phi.num_incoming == 2


# =============================================================================
# Issue 4: string attributes
# =============================================================================


def test_add_unknown_enum_attribute_points_to_add_string():
    with llvm.create_context() as ctx, ctx.create_module("attrs") as mod:
        fn = mod.add_function("f", ctx.types.function(ctx.types.void, []))

        expect_assertion_error(
            lambda: fn.attributes.add("instcombine-no-verify-fixpoint"), "add_string"
        )
        # Typos of enum attributes are still rejected, not turned into strings.
        expect_assertion_error(
            lambda: fn.attributes.add("noretrun"), "unknown enum attribute kind"
        )
        assert len(fn.attributes) == 0

        fn.attributes.add_string("instcombine-no-verify-fixpoint")
        assert "instcombine-no-verify-fixpoint" in fn.attributes
        assert '"instcombine-no-verify-fixpoint"' in mod.to_string()


# =============================================================================
# Issue 7: calling conventions
# =============================================================================


def test_call_inherits_calling_convention_of_function():
    with llvm.create_context() as ctx, ctx.create_module("cc") as mod:
        i32, ptr = ctx.types.i32, ctx.types.ptr
        fn_ty = ctx.types.function(i32, [ptr, ptr])
        ext = mod.add_function("FindFirstFileW", fn_ty)
        ext.calling_conv = llvm.CallConv.X86Stdcall
        plain = mod.add_function("plain", fn_ty)
        f = mod.add_function("f", fn_ty)
        args = [f.get_param(0), f.get_param(1)]
        with f.append_basic_block("entry").create_builder() as b:
            direct = b.call(ext, args, "direct")
            default = b.call(plain, args, "default")
            # Every way of calling a Function directly starts out with its
            # calling convention, also when the function type is given.
            explicit = b.call(fn_ty, ext, args, "explicit")
            bundled = b.call_with_operand_bundles(fn_ty, ext, args, [], "bundled")
            # The callee of an indirect call is unknown: LLVM's default (ccc).
            indirect = b.call(fn_ty, f.get_param(0), args, "indirect")
            b.ret(direct)

        assert direct.instruction_call_conv == llvm.CallConv.X86Stdcall
        assert default.instruction_call_conv == llvm.CallConv.C
        assert explicit.instruction_call_conv == llvm.CallConv.X86Stdcall
        assert bundled.instruction_call_conv == llvm.CallConv.X86Stdcall
        assert indirect.instruction_call_conv == llvm.CallConv.C
        text = mod.to_string()
        assert "%direct = call x86_stdcallcc i32 @FindFirstFileW(" in text
        assert "%default = call i32 @plain(" in text
        assert "%explicit = call x86_stdcallcc i32 @FindFirstFileW(" in text
        assert "%bundled = call x86_stdcallcc i32 @FindFirstFileW(" in text
        assert "%indirect = call i32 %0(" in text
        assert mod.verify(), mod.verification_error

        # A deliberate mismatch is still possible.
        explicit.calling_conv = llvm.CallConv.C
        assert "%explicit = call i32 @FindFirstFileW(" in mod.to_string()


def test_invoke_inherits_calling_convention_of_function():
    with llvm.create_context() as ctx, ctx.create_module("cc_invoke") as mod:
        void = ctx.types.void
        fn_ty = ctx.types.function(void, [])
        callee = mod.add_function("callee", fn_ty)
        callee.calling_conv = llvm.CallConv.Fast
        f = mod.add_function("f", fn_ty)
        entry = f.append_basic_block("entry")
        normal, unwind = f.append_basic_block("normal"), f.append_basic_block("unwind")
        with entry.create_builder() as b:
            invoke = b.invoke_with_operand_bundles(
                fn_ty, callee, [], normal, unwind, [], ""
            )

        assert invoke.instruction_call_conv == llvm.CallConv.Fast
        assert "invoke fastcc void @callee()" in mod.to_string()


def test_calling_conv_property_on_call_instructions():
    with llvm.create_context() as ctx, ctx.create_module("cc_alias") as mod:
        i32 = ctx.types.i32
        fn_ty = ctx.types.function(i32, [])
        callee = mod.add_function("callee", fn_ty)
        callee.calling_conv = llvm.CallConv.Fast
        f = mod.add_function("f", fn_ty)
        with f.append_basic_block("entry").create_builder() as b:
            call = b.call(fn_ty, callee, [], "r")
            ret = b.ret(call)

        # Same name as Function.calling_conv.
        assert call.calling_conv == llvm.CallConv.Fast
        call.calling_conv = llvm.CallConv.C
        assert call.calling_conv == llvm.CallConv.C
        assert call.instruction_call_conv == llvm.CallConv.C
        call.calling_conv = callee.calling_conv
        assert call.calling_conv == llvm.CallConv.Fast
        assert call.instruction_call_conv == llvm.CallConv.Fast
        assert "call fastcc i32 @callee()" in mod.to_string()

        # A function reached through a plain Value behaves like Function.
        called = call.called_value
        assert called.calling_conv == llvm.CallConv.Fast
        called.calling_conv = llvm.CallConv.Cold
        assert callee.calling_conv == llvm.CallConv.Cold

        expect_assertion_error(lambda: ret.calling_conv, "calling_conv requires")
        expect_assertion_error(
            lambda: setattr(ret, "calling_conv", llvm.CallConv.C),
            "calling_conv requires",
        )


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
