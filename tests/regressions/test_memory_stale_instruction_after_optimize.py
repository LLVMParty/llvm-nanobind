"""
Regression for stale IR wrappers after LLVM passes ran.

Historical failure:
- `Module.optimize()` erased an `alloca` that still had a live Python `Value`
  wrapper. The builder accepted the stale wrapper as an operand and emitted
  `store i64 7, ptr <badref>`. `Module.verify_or_raise()` then dereferenced freed
  LLVM storage and crashed the process (Windows access violation).

Root cause:
- Passes free IR without notifying the bindings, and nothing invalidated the
  wrappers that pointed at it.

Current contract:
- Running passes (optimize, run_passes, emit_*) advances a pass epoch, even if
  the pipeline fails.
- Wrappers for instructions, basic blocks and things hanging off them (uses,
  builder positions, operand bundles, ...) from an older epoch raise
  LLVMMemoryError before calling LLVM-C. They must be looked up again.
- Constants referring to a global expire as well. Passes free the ones without
  users even if the global survives, which used to crash when they were reused.
- Functions, globals and arguments stay usable unless a pass erased them.
"""

import llvm


def expect_memory_error(action, expected: str):
    try:
        action()
    except llvm.LLVMMemoryError as exc:
        assert expected.lower() in str(exc).lower(), str(exc)
    else:
        raise AssertionError(f"expected LLVMMemoryError containing {expected!r}")


def add_stack_slot_function(ctx, mod, name="f"):
    """Add `i64 name(i64)` with a stack slot that SROA removes."""
    i64 = ctx.types.i64
    fn = mod.add_function(name, ctx.types.function(i64, [i64]))
    entry = fn.append_basic_block("entry")
    with entry.create_builder() as ir:
        slot = ir.alloca(i64, "slot")
        ir.store(fn.get_param(0), slot)
        ir.ret(ir.load(i64, slot))
    return fn, entry, slot


def test_stale_operand_raises_instead_of_crashing():
    """The original crash: an erased alloca used as a store operand."""
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("stale_operand") as mod:
            fn, _, slot = add_stack_slot_function(ctx, mod)
            mod.verify_or_raise()

            mod.optimize("default<O2>")

            with fn.entry_block.terminator.create_builder() as ir:
                expect_memory_error(
                    lambda: ir.store(i64.constant(7), slot), "passes ran"
                )
            expect_memory_error(lambda: slot.name, "passes ran")
            expect_memory_error(lambda: str(slot), "passes ran")

            # The rejected store must not have left anything behind.
            assert "badref" not in str(mod)
            assert "store" not in str(mod)
            mod.verify_or_raise()


def test_all_pass_entry_points_expire_instructions():
    def optimize_function(mod, fn):
        fn.optimize("sroa")

    def run_passes(mod, fn):
        mod.run_passes("default<O2>")

    def failing_pipeline(mod, fn):
        try:
            mod.optimize("not-a-real-pass")
        except llvm.LLVMError:
            return
        raise AssertionError("expected LLVMError")

    def emit_object(mod, fn):
        assert mod.emit_object()

    def emit_assembly(mod, fn):
        assert mod.emit_assembly()

    for run in (
        optimize_function,
        run_passes,
        failing_pipeline,
        emit_object,
        emit_assembly,
    ):
        with llvm.create_context() as ctx:
            with ctx.create_module(run.__name__) as mod:
                fn, entry, slot = add_stack_slot_function(ctx, mod)
                run(mod, fn)
                expect_memory_error(lambda: slot.name, "passes ran")
                expect_memory_error(lambda: entry.name, "passes ran")
                mod.verify_or_raise()


def test_wrappers_can_be_looked_up_again():
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("relookup") as mod:
            fn, _, _ = add_stack_slot_function(ctx, mod)
            mod.optimize("default<O2>")

            term = fn.entry_block.terminator
            with term.create_builder() as ir:
                total = ir.add(fn.get_param(0), i64.constant(1), "total")
            term.set_operand(0, total)
            mod.verify_or_raise()
            assert "add i64" in str(fn)

            # Each run starts a new epoch.
            mod.optimize("default<O2>")
            expect_memory_error(lambda: total.name, "passes ran")
            mod.verify_or_raise()


def test_basic_block_wrappers_expire():
    with llvm.create_context() as ctx:
        with ctx.create_module("stale_block") as mod:
            fn = mod.add_function("f", ctx.types.function(ctx.types.void, []))
            entry = fn.append_basic_block("entry")
            tail = fn.append_basic_block("tail")
            tail_value = tail.as_value()
            with entry.create_builder() as ir:
                ir.br(tail)
            with tail.create_builder() as ir:
                ir.ret_void()

            mod.optimize("function(simplifycfg)")
            assert fn.basic_block_count == 1

            expect_memory_error(lambda: tail.instructions, "passes ran")
            expect_memory_error(lambda: tail.create_builder(), "passes ran")
            expect_memory_error(lambda: tail_value.name, "passes ran")


def test_builder_position_expires_until_repositioned():
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("stale_builder") as mod:
            fn, entry, slot = add_stack_slot_function(ctx, mod)
            pending = slot.create_builder()
            with entry.create_builder() as ir:
                mod.optimize("default<O2>")
                expect_memory_error(lambda: ir.insert_block, "insertion point")
                expect_memory_error(
                    lambda: ir.alloca(i64, "dangling"), "insertion point"
                )

                ir.position_before(fn.entry_block.terminator)
                ir.alloca(i64, "repositioned")
                mod.optimize("function(instcombine)")
                ir.position_at_end(fn.entry_block)
                assert ir.insert_block == fn.entry_block

            # Position captured by create_builder(), but not entered in time.
            expect_memory_error(lambda: pending.__enter__(), "insertion point")
            mod.verify_or_raise()


def test_objects_attached_to_instructions_expire():
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("stale_attached") as mod:
            fn, entry, slot = add_stack_slot_function(ctx, mod)
            use = slot.uses[0]
            local_md = slot.as_metadata()
            md_view = slot.metadata
            bundle = llvm.create_operand_bundle("tag", [slot], ctx)
            constant_bundle = llvm.create_operand_bundle("tag", [i64.constant(1)], ctx)
            with entry.terminator.create_builder() as ir:
                call = ir.call(fn, [i64.constant(3)], "call")
            attributes = call.callsite_attributes

            mod.optimize("default<O2>")

            expect_memory_error(lambda: use.user, "passes ran")
            expect_memory_error(lambda: local_md.kind, "passes ran")
            expect_memory_error(lambda: "dbg" in md_view, "passes ran")
            expect_memory_error(lambda: bundle.get_arg_at_index(0), "passes ran")
            expect_memory_error(lambda: len(attributes), "passes ran")
            assert constant_bundle.get_arg_at_index(0) == i64.constant(1)


def test_surviving_functions_globals_and_arguments_stay_usable():
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("survivors") as mod:
            fn, _, _ = add_stack_slot_function(ctx, mod)
            param = fn.get_param(0)
            g = mod.add_global(i64, "g")
            g.initializer = i64.constant(1)
            constant = i64.constant(5)

            for _ in range(2):
                mod.optimize("default<O2>")
                assert fn.name == "f"
                assert param.type == i64
                assert g.name == "g"
                assert constant.type == i64


def test_erased_function_and_argument_raise():
    with llvm.create_context() as ctx:
        with ctx.create_module("erased_function") as mod:
            dead, _, _ = add_stack_slot_function(ctx, mod, "dead")
            dead.linkage = llvm.Linkage.Internal
            param = dead.get_param(0)

            mod.optimize("globaldce")
            assert mod.get_function("dead") is None

            expect_memory_error(lambda: dead.name, "erased")
            expect_memory_error(lambda: param.name, "erased")


def test_constants_referring_to_globals_expire():
    # Internal: globaldce erases the global. External: the global survives, but
    # the unused constant expression is freed. Both used to crash.
    for linkage, pipeline in (
        (llvm.Linkage.Internal, "globaldce"),
        (llvm.Linkage.External, "default<O2>"),
    ):
        with llvm.create_context() as ctx:
            i64 = ctx.types.i64
            with ctx.create_module("stale_constants") as mod:
                fn, entry, _ = add_stack_slot_function(ctx, mod)
                g = mod.add_global(i64, "g")
                g.initializer = i64.constant(1)
                g.linkage = linkage
                with entry.terminator.create_builder() as ir:
                    address = ir.ptrtoint(g, i64)
                assert address.is_constant_expr
                nested = i64.array_const([i64.constant(1), address])
                block_address = entry.block_address()
                bundle = llvm.create_operand_bundle("tag", [address], ctx)
                global_md = g.as_metadata()
                plain = [
                    i64.constant(1),
                    ctx.types.ptr.null(),
                    i64.array_const(
                        [i64.constant(1), i64.constant(2)]
                    ),
                ]

                mod.optimize(pipeline)

                expect_memory_error(lambda: address.get_operand(0), "passes ran")
                expect_memory_error(lambda: str(nested), "passes ran")
                expect_memory_error(lambda: str(block_address), "passes ran")
                expect_memory_error(lambda: bundle.get_arg_at_index(0), "passes ran")
                expect_memory_error(lambda: global_md.kind, "passes ran")
                term = fn.entry_block.terminator
                expect_memory_error(lambda: term.set_operand(0, address), "passes ran")
                for constant in plain:
                    assert str(constant)
                mod.verify_or_raise()

                if linkage == llvm.Linkage.External:
                    with term.create_builder() as ir:
                        term.set_operand(0, ir.ptrtoint(g, i64))
                    mod.verify_or_raise()


def test_passes_on_other_module_do_not_expire_wrappers():
    with llvm.create_context() as ctx:
        with ctx.create_module("a") as a, ctx.create_module("b") as b:
            _, entry, slot = add_stack_slot_function(ctx, a)
            add_stack_slot_function(ctx, b)
            g = a.add_global(ctx.types.i64, "g")
            with entry.terminator.create_builder() as ir:
                address = ir.ptrtoint(g, ctx.types.i64)
            b.optimize("default<O2>")
            assert address.get_operand(0) == g
            assert slot.name == "slot"
            assert entry.name == "entry"


def test_instruction_built_in_detached_block_expires():
    """The wrapper is created before its block belongs to any module."""
    with llvm.create_context() as ctx:
        i64 = ctx.types.i64
        with ctx.create_module("detached") as mod:
            fn = mod.add_function("f", ctx.types.function(i64, [i64]))
            block = ctx.create_basic_block("entry")
            with ctx.create_builder(block) as ir:
                dead = ir.add(fn.get_param(0), i64.constant(1), "dead")
                ir.ret(fn.get_param(0))
            fn.append_existing_basic_block(block)
            assert dead.name == "dead"

            mod.optimize("default<O2>")
            expect_memory_error(lambda: dead.name, "passes ran")
            expect_memory_error(lambda: block.name, "passes ran")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
