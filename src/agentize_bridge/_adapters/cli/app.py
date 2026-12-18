import sys
from pathlib import Path

from .commands import Executor
from .output import emit
from .parser import create_parser


def run_cli(argv: list[str] | None = None, *, prog: str = "agentize-bridge") -> int:
    parser = create_parser(prog)
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        parser.print_help(file=sys.stdout)
        parser.exit()

    options = parser.parse_args(argv)
    result = Executor(prog, options, is_terminal=sys.stdout.isatty()).execute()
    emit(result)
    return result.exit_code


def main() -> int:
    prog = Path(sys.argv[0]).name.removesuffix(".exe")
    return run_cli(prog=prog)
