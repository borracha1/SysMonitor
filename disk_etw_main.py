"""Windowless entry point for SysMonitor-DiskIO.exe (elevated real-time ETW helper)."""
import sys

from self_check import is_self_check, run_self_check


def main() -> int:
    if is_self_check(sys.argv[1:]):
        return run_self_check("disk-io", ("disk_etw",), uia=False, check_tk=False)
    from disk_etw import run_etw_helper_main
    return run_etw_helper_main()


if __name__ == "__main__":
    sys.exit(main())
