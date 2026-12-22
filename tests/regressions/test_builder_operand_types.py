"""
Regression for hard crashes and hangs caused by invalid operands.

Historical failure:
- LLVM checks operand types with assertions, which release builds compile out.
  Mistyped operands read out of bounds, corrupted the heap or looped forever,
  mostly while constant folding. Examples: `ir.not_(ptr)` hung,
  `ir.add(vector_constant, scalar_constant)` corrupted the heap, and
  `br.unwind_dest` read past the operand list (crashing only sometimes).

Current contract:
- Invalid operands raise LLVMAssertionError before calling LLVM-C, and the IR is
  left unchanged.
- Everything that is valid IR is still accepted.
"""

import llvm

SOURCE = """
%S = type { i32, ptr }
@g = global i32 1
declare void @ext(i32)
declare i32 @pers(...)
define void @f(i32 %x, ptr %p, double %d, <4 x i32> %v, %S %s, i1 %c, <vscale x 4 x i32> %n) personality ptr @pers {
entry:
  br i1 %c, label %plain, label %inv
plain:
  br label %exit
inv:
  invoke void @ext(i32 1) to label %exit unwind label %lp
exit:
  ret void
lp:
  %l = landingpad { ptr, i32 } cleanup
  resume { ptr, i32 } %l
}
"""


class Fixture:
    """Values of every kind and a builder in a scratch function."""

    def __init__(self, ctx, mod, ir):
        self.ctx, self.mod, self.ir, self.types = ctx, mod, ir, ctx.types
        self.f = mod.get_function("f")
        self.x, self.p, self.d, self.v, self.s, self.c, self.n = self.f.params
        self.g = mod.get_global("g")
        self.ext = mod.get_function("ext")
        self.blocks = {b.name: b for b in self.f.basic_blocks}


def run(test):
    with llvm.create_context() as ctx:
        with ctx.parse_ir(SOURCE) as mod:
            fn = mod.get_function("f")
            assert fn is not None
            scratch = fn.append_basic_block("scratch")
            with scratch.create_builder() as ir:
                test(Fixture(ctx, mod, ir))


def expect_assertion(name, action, expected: str):
    try:
        action()
    except llvm.LLVMAssertionError as exc:
        assert expected.lower() in str(exc).lower(), f"{name}: {exc}"
    else:
        raise AssertionError(f"{name}: expected LLVMAssertionError")


def test_branch_properties():
    def test(t):
        plain = t.blocks["plain"].terminator
        conditional = t.blocks["entry"].terminator
        invoke = t.blocks["inv"].terminator
        # These read out of bounds, which did not crash every time.
        for _ in range(50):
            expect_assertion("condition", lambda: plain.condition, "conditional")
            expect_assertion("unwind_dest", lambda: plain.unwind_dest, "invoke")
            expect_assertion(
                "get_successor", lambda: plain.get_successor(1), "Invalid successor"
            )
        assert conditional.condition == t.c
        assert invoke.unwind_dest == t.blocks["lp"]
        assert conditional.get_successor(1) == t.blocks["inv"]

    run(test)


def test_invalid_builder_operands():
    def test(t):
        ir, T = t.ir, t.types
        i32, one, vec = T.i32, T.i32.constant(1), T.vector(T.i32, 4)
        order = llvm.AtomicOrdering.SequentiallyConsistent
        add = llvm.AtomicRMWBinOp.Add
        two = [one, one]
        before = str(t.mod)
        cases = {
            # Used to loop forever
            "not ptr": (lambda: ir.not_(t.p), "integer"),
            "and globals": (lambda: ir.and_(t.g, t.g), "integer"),
            "insert_element scalar": (
                lambda: ir.insert_element(t.g, one, one),
                "a vector",
            ),
            # Used to corrupt the heap
            "shl shape": (lambda: ir.shl(vec.null(), one), "same type"),
            "sdiv shape": (lambda: ir.sdiv(vec.null(), one), "same type"),
            # Used to be access violations or illegal instructions
            "fadd ints": (lambda: ir.fadd(one, one), "floating-point"),
            "fcmp ints": (
                lambda: ir.fcmp(llvm.RealPredicate.OEQ, one, one),
                "floating-point",
            ),
            "neg block": (
                lambda: ir.neg(t.blocks["exit"].as_value()),
                "integer",
            ),
            "binop opcode": (
                lambda: ir.binop(llvm.Opcode.PHI, t.x, t.x),
                "binary operator",
            ),
            "cast opcode": (
                lambda: ir.cast(llvm.Opcode.Add, t.x, i32),
                "compatible",
            ),
            "sitofp": (lambda: ir.sitofp(one, T.i8), "compatible"),
            "uitofp same type": (lambda: ir.uitofp(one, i32), "compatible"),
            "trunc void": (lambda: ir.trunc(t.p, T.void), "compatible"),
            "zext narrowing": (lambda: ir.zext(t.x, T.i8), "compatible"),
            "bitcast size": (lambda: ir.bitcast(t.x, T.i64), "compatible"),
            "alloca void": (lambda: ir.alloca(T.void), "known size"),
            "alloca count": (lambda: ir.alloca(i32, t.p), "integer count"),
            "load void": (lambda: ir.load(T.void, t.p), "known size"),
            "load int": (lambda: ir.load(i32, t.x), "pointer operand"),
            "store int": (lambda: ir.store(t.x, t.x), "pointer operand"),
            "gep into int": (lambda: ir.gep(i32, t.p, two), "aggregates"),
            "gep struct index": (
                lambda: ir.gep(t.s.type, t.p, [one, i32.constant(2)]),
                "in range",
            ),
            "gep variable struct index": (
                lambda: ir.inbounds_gep(t.s.type, t.p, [one, t.x]),
                "constant i32",
            ),
            "struct_gep int": (lambda: ir.struct_gep(i32, t.p, 1), "struct"),
            "struct_gep index": (
                lambda: ir.struct_gep(t.s.type, t.p, 2),
                "index 2",
            ),
            "extract_value int": (lambda: ir.extract_value(t.x, 0), "struct"),
            "insert_value index": (
                lambda: ir.insert_value(t.s, one, 2),
                "index 2",
            ),
            "insert_value type": (
                lambda: ir.insert_value(t.s, t.p, 0),
                "type i32",
            ),
            "extract_element int": (
                lambda: ir.extract_element(t.x, one),
                "a vector",
            ),
            "shuffle ints": (
                lambda: ir.shuffle_vector(t.x, t.x, vec.null()),
                "two vector",
            ),
            "shuffle variable mask": (
                lambda: ir.shuffle_vector(t.v, t.v, t.v),
                "constant integer",
            ),
            "shuffle range": (
                lambda: ir.shuffle_vector(
                    t.v, t.v, i32.vector_const([i32.constant(8)])
                ),
                "index 0",
            ),
            "shuffle scalable mask": (
                lambda: ir.shuffle_vector(t.n, t.n, i32.vector_const([one])),
                "zero or undef",
            ),
            "splat struct": (lambda: ir.vector_splat(4, t.s), "integer"),
            "atomic void": (
                lambda: ir.atomic_rmw(add, t.x, one, order, False),
                "pointer operand",
            ),
            "cmpxchg types": (
                lambda: ir.atomic_cmpxchg(t.p, one, t.p, order, order, False),
                "same type",
            ),
            "fence scope": (
                lambda: ir.fence_sync_scope(order, 1000),
                "unknown sync scope",
            ),
            "call type": (lambda: ir.call(i32, t.ext, [one]), "non-function"),
            "call count": (lambda: ir.call(t.ext, []), "0 arguments"),
            "call argument": (lambda: ir.call(t.ext, [t.p]), "argument 0"),
            "callbr type": (
                lambda: ir.callbr(i32, t.ext, t.blocks["exit"], [], [], []),
                "non-function",
            ),
        }
        for name, (action, expected) in cases.items():
            expect_assertion(name, action, expected)
        assert str(t.mod) == before

    run(test)


def test_invalid_constants_and_mutations():
    def test(t):
        T = t.types
        one = T.i32.constant(1)
        cases = {
            "null void": (lambda: T.void.null(), "null value"),
            "all_ones ptr": (lambda: T.ptr.all_ones(), "integer"),
            "empty words": (lambda: T.i32.constant([]), "at least one word"),
            "raw ptr array": (lambda: T.ptr.array_const(b"12345678"), "raw bytes"),
            "partial element": (lambda: T.i32.array_const(b"12345"), "multiple"),
            "array types": (lambda: T.i64.array_const([one]), "type i64"),
            "array variable": (lambda: T.i32.array_const([t.x]), "constant"),
            "struct fields": (
                lambda: t.s.type.named_struct_const([one]),
                "1 fields",
            ),
            "vector variable": (lambda: T.i32.vector_const([t.x]), "constant"),
            "const gep": (
                lambda: T.i32.gep_const(t.g, [one, one], 0),
                "aggregates",
            ),
            "const_bitcast": (
                lambda: one.const_bitcast(T.void),
                "compatible",
            ),
            "set_operand": (
                lambda: T.ptr.array_const([t.g]).set_operand(0, t.g),
                "immutable",
            ),
            "md node": (
                lambda: t.g.replace_md_node_operand_with(0, t.ctx.md_string("x")),
                "metadata node",
            ),
        }
        for name, (action, expected) in cases.items():
            expect_assertion(name, action, expected)

    run(test)


def test_replacing_a_value_with_itself_does_nothing():
    def test(t):
        before = str(t.mod)
        # This used to hang.
        t.x.replace_all_uses_with(t.x)
        assert str(t.mod) == before

    run(test)


def test_valid_operands_are_accepted():
    def test(t):
        ir, T = t.ir, t.types
        i32, i64 = T.i32, T.i64
        vec, vec64 = T.vector(i32, 4), T.vector(i64, 4)
        zero, one = i32.constant(0), i32.constant(1)
        order = llvm.AtomicOrdering.SequentiallyConsistent
        nested = T.array(t.s.type, 3)

        ir.add(t.v, vec.null())
        ir.neg(t.v)
        ir.fneg(t.d)
        ir.icmp(llvm.IntPredicate.EQ, t.p, T.ptr.null())
        ir.icmp(llvm.IntPredicate.EQ, t.v, t.v)
        ir.fcmp(llvm.RealPredicate.OEQ, t.d, t.d)

        assert ir.zext(t.x, i32) == t.x  # Same type: returned unchanged
        ir.zext(t.v, vec64)
        ir.trunc(t.x, T.i8)
        ir.fptrunc(t.d, T.f32)
        ir.sitofp(t.x, T.f64)
        ir.bitcast(t.d, i64)
        ir.bitcast(t.v, T.vector(i64, 2))
        ir.int_cast2(t.x, i64, True)
        ir.int_cast2(t.x, T.i8, True)
        ir.pointer_cast(t.p, i64)
        ir.fp_cast(t.d, T.f32)
        ir.zext_or_bitcast(t.x, i32)

        ir.alloca(nested)
        ir.alloca(i32, t.x)
        ir.gep(i32, t.p, [t.x])
        ir.gep(nested, t.p, [zero, t.x, one])
        ir.gep(i32, t.p, [t.v])
        ir.gep(t.s.type, t.p, [t.v, vec.null()])
        ir.struct_gep(t.s.type, t.p, 1)
        ir.struct_gep(nested, t.p, 2)
        i32.gep_const(t.g, [one], 0)

        ir.extract_value(t.s, 1)
        ir.insert_value(t.s, t.p, 1)
        ir.insert_element(t.v, t.x, t.x)
        ir.extract_element(t.v, i64.constant(0))
        ir.shuffle_vector(t.v, t.v, i32.vector_const([one, i32.constant(7)]))
        ir.shuffle_vector(t.v, t.v, i32.vector_const([one, i32.undef()]))
        ir.shuffle_vector(t.v, t.v, i64.vector_const([i64.constant(5)]))
        ir.shuffle_vector(t.n, t.n, t.n.type.null())
        ir.shuffle_vector(t.n, t.n, vec64.null())
        ir.vector_splat(4, t.x)

        ir.call(t.ext, [t.x])
        ir.call(T.function(T.void, []), t.p, [])
        ir.call(T.function(i32, [i32], True), t.p, [t.x, t.p, t.d], "varargs")
        scope = t.ctx.get_sync_scope_id("test-scope")
        fence = ir.fence_sync_scope(order, scope)
        assert fence.atomic_sync_scope_id == scope
        ir.atomic_cmpxchg(t.p, t.p, t.p, order, order, False)
        ir.ret_void()

        T.f64.all_ones()
        vec.all_ones()
        T.f32.array_const(b"12345678")
        t.s.type.named_struct_const([one, t.g])
        t.g.const_bitcast(T.ptr)
        t.mod.verify_or_raise()

    run(test)


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"{name}: PASSED")
