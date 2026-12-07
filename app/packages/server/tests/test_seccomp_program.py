import ctypes
import gc
import struct

from radium226.vpn_passthrough.server.linux import SeccompProgram

# A filter which allows everything: BPF_RET | BPF_K, SECCOMP_RET_ALLOW
ALLOW_ALL = struct.pack("HBBI", 0x06, 0, 0, 0x7FFF0000)


def _programs() -> list[SeccompProgram]:
    """Made in a function of their own, whose locals are gone once it returns, as in make_preexec_fn."""
    return [SeccompProgram(ALLOW_ALL * 4)]


def test_a_program_keeps_its_instructions_once_what_made_it_is_gone() -> None:
    programs = _programs()
    gc.collect()
    # What the freed memory would be reused for
    reused = [ctypes.create_string_buffer(b"\xff" * len(ALLOW_ALL * 4)) for _ in range(1000)]

    (program,) = programs
    assert program.fprog.len == 4
    assert ctypes.string_at(program.fprog.filter, len(ALLOW_ALL * 4)) == ALLOW_ALL * 4
    assert reused
