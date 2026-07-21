"""sandbox/utility.py js_objects: read JS-embedded object-literal arrays (NOT JSON).
Two-step: keys=False locates by VALUE substring and returns the array's KEY NAMES;
keys=True scores arrays by those KEYS (avg per object) and returns the OBJECTS."""
import importlib.util
from pathlib import Path

_p = Path(__file__).resolve().parents[2] / "sandbox" / "utility.py"
_spec = importlib.util.spec_from_file_location("sbutil", _p)
U = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(U)

# bundle-shaped: unquoted keys, backtick multi-line description, nested array; a 'log' array that
# SHARES some keys (title/description); a 'nav' array that shares none.
BUNDLE = (
    'var wR=[{id:"a",title:"Eng",department:"Engineering",location:"SF",type:"Full-time",'
    'tags:["x","y"],description:`Build things.\nLine two.`},'
    '{id:"b",title:"PM",department:"Product",location:"NYC",description:`Plan.`}];'
    'var log=[{title:"Release 1",description:"notes"},{title:"Release 2",description:"more"}];'
    'var nav=[{label:"Home"},{label:"Jobs"}];'
)


def test_locate_returns_key_names():
    found = U.js_objects(BUNDLE, contains=["Eng", "PM"])      # keys=False -> locate by value
    assert isinstance(found, list) and all(isinstance(k, str) for k in found)
    assert "title" in found and "department" in found and "location" in found


def test_extract_returns_objects():
    jobs = U.js_objects(BUNDLE, contains=["title", "department", "location"], keys=True)
    assert len(jobs) == 2
    assert jobs[0]["title"] == "Eng" and jobs[0]["department"] == "Engineering"
    assert jobs[0]["tags"] == ["x", "y"]                       # nested array
    assert "Build things." in jobs[0]["description"]
    assert "Line two." in jobs[0]["description"]               # backtick kept the newline content


def test_extract_density_beats_shared_keys():
    # 'log' has title+description as keys too; jobs has more of the requested keys per object -> wins
    jobs = U.js_objects(BUNDLE, contains=["title", "description", "department", "location"], keys=True)
    assert jobs and jobs[0]["title"] == "Eng"


def test_extract_value_types():
    out = U.js_objects('[{a:1,b:true,c:null,d:"x",e:1.5}]', contains=["a", "b", "d"], keys=True)
    assert out == [{"a": 1, "b": True, "c": None, "d": "x", "e": 1.5}]


def test_empty_when_no_array():
    assert U.js_objects("var x = 5;", contains=["title"]) == []
    assert U.js_objects("", contains=["title"], keys=True) == []
