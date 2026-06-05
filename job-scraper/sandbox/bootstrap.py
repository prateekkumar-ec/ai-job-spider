import sys
import ast
import json
import linecache
import traceback

PAGE = "__JOB_PAGE__"
ERROR = "__JOB_ERROR__"
END = "__JOB_END__"

SRC = sys.stdin.read().replace("\x00", "")  # a stray null byte (model artifact) makes compile()
#   raise "source code string cannot contain null bytes"; it's never valid Python, so just drop it.
# We exec() the code from a string named "scraper", so a traceback would show the line NUMBER but
# not the line itself (it's not on disk). Register it in linecache so traceback.format_exc() prints
# the actual failing source line — the model debugs the exact expression, not a bare line number.
# (strip_self_drive only drops nodes, never renumbers, so original line numbers still line up.)
linecache.cache["scraper"] = (len(SRC), None, SRC.splitlines(keepends=True), "scraper")
ns = {}


def strip_self_drive(src):
    # This host is the ONLY consumer of scrape(). If the generated code ALSO drives it at module
    # level (e.g. `list(scrape())`, `for x in scrape(): ...`, a bare `scrape()`), that runs the
    # whole generator during exec() — emitting NO page markers (only scrape's show() prints), so
    # the idle watchdog (reset only by emitted pages) kills the cage before our emit loop ever
    # runs: logs full, rows 0. Drop any top-level statement that references `scrape` (keep its def
    # plus any other def/class); then we call scrape() exactly once below and consume the yields.
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return src  # let compile() below raise the real error with a traceback
    tree.body = [n for n in tree.body
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                 or not any(isinstance(x, ast.Name) and x.id == "scrape" for x in ast.walk(n))]
    return ast.fix_missing_locations(tree)


def emit(marker, payload):
    payload = payload.replace("\r", " ").replace("\n", "\\n")
    sys.stdout.write("\n" + marker + payload + END + "\n")
    sys.stdout.flush()


try:
    exec(compile(strip_self_drive(SRC), "scraper", "exec"), ns)
    if "scrape" not in ns:
        raise RuntimeError("no scrape() defined")
    result = ns["scrape"]()
    if isinstance(result, (list, dict)):
        result = [result]
    if result is None:  # a plain function that builds records but forgot to yield/return them
        raise RuntimeError(
            "scrape() returned None — it must `yield` each page's records as a list (making it a "
            "generator), or `return` a list of records. You built/show()'d records but never "
            "yielded or returned them.")
    pages = 0
    for batch in result:
        if isinstance(batch, dict):
            batch = [batch]
        if not isinstance(batch, list):
            raise RuntimeError("scrape() must yield lists of records")
        emit(PAGE, json.dumps(batch)[:5_000_000])
        pages += 1
    if pages == 0:
        emit(PAGE, "[]")
except Exception:
    emit(ERROR, traceback.format_exc()[:20000])
