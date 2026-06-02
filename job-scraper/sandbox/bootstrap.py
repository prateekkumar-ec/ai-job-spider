import sys
import json
import traceback

PAGE = "__JOB_PAGE__"
ERROR = "__JOB_ERROR__"
END = "__JOB_END__"

SRC = sys.stdin.read()
ns = {}


def emit(marker, payload):
    payload = payload.replace("\r", " ").replace("\n", "\\n")
    sys.stdout.write("\n" + marker + payload + END + "\n")
    sys.stdout.flush()


try:
    exec(compile(SRC, "scraper", "exec"), ns)
    if "scrape" not in ns:
        raise RuntimeError("no scrape() defined")
    result = ns["scrape"]()
    if isinstance(result, (list, dict)):
        result = [result]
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
