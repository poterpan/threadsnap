import base64
import gzip
import json

from threadsnap.cli import main
from threadsnap.providers.import_har import ImportProvider, load_bundle

SECRET = "SECRET-COOKIE-VALUE-123"


def make_har(fx, tmp_path):
    reps = fx("profile_replies")
    posts = fx("profile_posts")
    html = "<html><body>" + "".join(
        f'<script type="application/json" data-sjs>{s}</script>' for s in posts["scripts"]) + "</body></html>"
    entries = [
        {"request": {"method": "POST", "url": "https://www.threads.com/api/graphql?x=1",
                     "headers": [{"name": "Cookie", "value": SECRET}, {"name": "Authorization", "value": SECRET}],
                     "cookies": [{"name": "sessionid", "value": SECRET}]},
         "response": {"status": 200, "headers": [{"name": "Set-Cookie", "value": SECRET}],
                      "content": {"mimeType": "application/json", "text": reps["scripts"][0]}}},
        {"request": {"method": "GET", "url": "https://www.threads.com/@zeke_6973", "headers": [{"name": "Cookie", "value": SECRET}]},
         "response": {"status": 200, "content": {"mimeType": "text/html", "text": html}}},
        {"request": {"method": "GET", "url": "https://static.example.invalid/app.js"},
         "response": {"status": 200, "content": {"mimeType": "text/javascript", "text": "var a=1"}}},
        {"request": {"method": "POST", "url": "https://www.threads.com/graphql/query",
                     "headers": [{"name": "X-Token", "value": SECRET}]},
         "response": {"status": 200, "content": {"mimeType": "application/json", "encoding": "base64",
                                                 "text": base64.b64encode(b'{"data": {}}').decode()}}},
    ]
    p = tmp_path / "min.har"
    p.write_text(json.dumps({"log": {"version": "1.2", "entries": entries}}))
    return p


def test_har_import_extracts_posts_and_contexts(fx, tmp_path):
    har = make_har(fx, tmp_path)
    b = load_bundle(har)
    assert b.entries_seen == 4 and b.entries_used == 3
    prov = ImportProvider(har, "zeke_6973")
    assert prov.name == "import_har"
    assert len(prov.result.posts) >= 8  # profile html + replies graphql body
    assert len(prov.get_user_authored_replies("zeke_6973").items) >= 4
    assert all(p.source.provider == "import_har" for p in prov.result.posts)


def test_cli_import_never_stores_secrets(fx, tmp_path, capsys):
    har = make_har(fx, tmp_path)
    data = tmp_path / "data"
    rc = main(["import", str(har), "--source-username", "zeke_6973", "--data-dir", str(data)])
    out = capsys.readouterr().out
    assert rc == 0 and SECRET not in out
    rep = json.loads(out)
    assert rep["posts"]["new"] > 0 and rep["reply_contexts"]["new"] >= 4
    for f in data.rglob("*"):
        if f.is_file():
            raw = f.read_bytes()
            if f.suffix == ".gz":
                raw = gzip.decompress(raw)
            assert SECRET.encode() not in raw, f
            assert b"sessionid" not in raw and b"Cookie" not in raw, f
    # idempotent second import
    main(["import", str(har), "--source-username", "zeke_6973", "--data-dir", str(data)])
    rep2 = json.loads(capsys.readouterr().out)
    assert rep2["posts"]["new"] == 0 and rep2["reply_contexts"]["new"] == 0


def test_plain_json_import(fx, tmp_path):
    p = tmp_path / "x.json"
    p.write_text(fx("profile_replies")["scripts"][0])
    prov = ImportProvider(p, "zeke_6973")
    assert len(prov.result.reply_contexts) == 4
