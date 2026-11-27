import sys


def main(argv):
    if "--version" in argv:
        from . import server
        print(f"steel-hand {server.VERSION}")
        return 0
    if not ("-h" in argv or "--help" in argv):
        # Before anything reads the environment: an MCP client may have started us with a stripped
        # one (Claude Desktop does).  Fills only unset variables; children inherit them.
        from . import env
        env.recover_session_env()
    from . import server
    if "--selftest" in argv or "--doctor" in argv:
        return server.selftest()
    if "-h" in argv or "--help" in argv:
        print("usage: python3 -m steelhand [--selftest | --doctor | --version]\n"
              "Runs the Steel Hand MCP server on stdio when given no arguments.\n"
              "--selftest / --doctor print non-injecting diagnostics (backends, indicator, environment).")
        return 0
    return server.serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
