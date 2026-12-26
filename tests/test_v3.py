import datetime as dt
import json
import os
import sys

import pytest

os.environ.update(GEMINI_API_KEY="test-key", SECRET_TOKENS="tok", JURY_STORE="memory", SECRET_TOKEN="")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as proxy  # noqa: E402
import jury  # noqa: E402
import jury_text  # noqa: E402
import trial  # noqa: E402

AUTH = {"Authorization": "Bearer tok"}
MSGS = [{"who": "me", "text": "今度ごはん行こう"}, {"who": "them", "text": "行きたい！いつ空いてる？"},
        {"who": "them", "text": "土曜はどう？"}]
JURY = {"jury_case": "食事に誘った<b>件</b>", "jury_defense": "日程を聞いた", "jury_prosecution": "社交辞令かも"}


def verdict(**over):
    v = dict(
        evidence=[{"message_id": 2, "reading": "前向き", "side": "defense", "weight": 9},
                  {"message_id": 99, "reading": "存在しない", "side": "defense", "weight": 1}],
        defense=[{"text": "自分から聞いた", "cites": [2, 99]}, {"text": "根拠なし", "cites": [50]}],
        prosecution=[{"text": "まだ早い", "cites": [3]}],
        outcome="mixed", ruling="前向きです。", score=80, next_step="土曜に決める", reply="土曜行こう", **JURY)
    v.update(over)
    return v


class Resp:
    def __init__(self, body=None, status=200, finish="STOP", raw=None):
        self.status_code = status
        self._b = raw if raw is not None else {"candidates": [{"finishReason": finish, "content": {"parts": [
            {"text": "考え中", "thought": True}, {"text": json.dumps(body)}]}}]}
        self.text = ""

    def json(self):
        return self._b


@pytest.fixture
def client(monkeypatch):
    proxy.app.testing = True
    proxy._hits_by_ip.clear(); proxy._hits_global.clear(); proxy._web_hits.clear(); proxy._last_alert.clear()
    proxy.jury_box = jury.Jury(jury.MemoryStore())
    proxy._jury_status.update(at=0.0, ok=False)
    return proxy.app.test_client()


def gemini(monkeypatch, *responses):
    calls, queue = [], list(responses)

    def fake(model, payload, timeout):
        calls.append((model, payload))
        r = queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(proxy, "_call_gemini", fake)
    return calls


def post(client, **body):
    return client.post("/v1/trial", headers=AUTH, json=dict({"lang": "ja", "messages": MSGS}, **body))


def test_invented_citations_are_dropped_and_outcome_follows_score(client, monkeypatch):
    calls = gemini(monkeypatch, Resp(verdict()))
    r = post(client).get_json()
    assert [e["message_id"] for e in r["evidence"]] == [2] and r["evidence"][0]["weight"] == 3
    assert r["defense"] == [{"text": "自分から聞いた", "cites": [2]}]
    assert (r["outcome"], r["score"]) == ("signal", 80) and r["jury_token"]
    cfg = calls[0][1]["generationConfig"]
    assert cfg["thinkingConfig"] == {"thinkingLevel": "low"}
    order = cfg["responseSchema"]["propertyOrdering"]
    assert order.index("evidence") < order.index("prosecution") < order.index("score")


@pytest.mark.parametrize("outcome", ["insufficient", "step_back", "danger", "underage"])
def test_unscored_outcomes_never_have_score_or_jury(client, monkeypatch, outcome):
    gemini(monkeypatch, Resp(verdict(outcome=outcome, score=90)))
    r = post(client).get_json()
    assert r["score"] is None and r["jury_token"] is None and r["outcome"] == outcome
    if outcome != "insufficient":
        assert r["reply"] == ""
    if outcome in ("danger", "underage"):
        assert r["evidence"] == r["defense"] == r["prosecution"] == [] and r["next_step"] == ""


def test_thinking_rejection_then_model_fallback(client, monkeypatch):
    calls = gemini(monkeypatch, Resp(status=400, body={}), Resp(status=503, body={}), Resp(verdict()))
    assert post(client).status_code == 200
    assert "thinkingConfig" not in calls[1][1]["generationConfig"]
    assert calls[2][0] == proxy.TRIAL_MODELS[1]


def test_uncited_verdict_is_retried_then_fails(client, monkeypatch):
    gemini(monkeypatch, *[Resp(verdict(defense=[])) for _ in range(4)])
    assert post(client).status_code == 502


def test_network_error_and_block(client, monkeypatch):
    gemini(monkeypatch, proxy.requests.Timeout(), proxy.requests.Timeout())
    assert post(client).status_code == 502
    gemini(monkeypatch, Resp(raw={"promptFeedback": {"blockReason": "SAFETY"}}))
    assert post(client).status_code == 422


@pytest.mark.parametrize("body", [{"messages": []}, {"messages": "x"}, {"messages": [{"who": "judge", "text": "a"}]},
                                  {"messages": [{"who": "me", "text": " "}]}, {"messages": MSGS * 60}, {"note": 5}])
def test_bad_input_is_rejected_without_calling_model(client, monkeypatch, body):
    calls = gemini(monkeypatch)
    assert post(client, **body).status_code == 400 and not calls and not proxy._hits_global


def test_auth_required_on_app_routes(client):
    for method, path in [("post", "/v1/trial"), ("get", "/v1/config"), ("post", "/v1/jury"),
                         ("get", "/v1/jury/x"), ("delete", "/v1/jury/x")]:
        assert getattr(client, method)(path).status_code == 401


def open_case(client, monkeypatch):
    gemini(monkeypatch, Resp(verdict()))
    token = post(client).get_json()["jury_token"]
    return client.post("/v1/jury", headers=AUTH, json={"jury_token": token}).get_json()


def test_jury_round_trip(client, monkeypatch):
    case = open_case(client, monkeypatch)
    path = "/j/" + case["id"]
    page = client.get(path)
    html = page.get_data(as_text=True)
    assert "&lt;b&gt;" in html and "<b>件" not in html and "80%" not in html
    assert "noindex" in page.headers["X-Robots-Tag"]
    assert client.post(path + "/vote", data={"choice": "yes"}).status_code == 303
    client.post(path + "/vote", data={"choice": "yes"})  # 二重投票は数えない
    other = proxy.app.test_client()
    other.post(path + "/vote", data={"choice": "no"})
    assert client.get("/v1/jury/" + case["id"], headers=AUTH).get_json() == {"yes": 1, "maybe": 0, "no": 1}
    assert "80%" in client.get(path).get_data(as_text=True)
    assert client.post(path + "/vote", data={"choice": "expires_at"}).status_code == 400
    assert client.delete("/v1/jury/" + case["id"], headers=dict(AUTH, **{"X-Owner-Key": "bad"})).status_code == 403
    assert client.delete("/v1/jury/" + case["id"], headers=dict(AUTH, **{"X-Owner-Key": case["owner_key"]})).status_code == 204
    assert client.get(path).status_code == 404


def test_page_invites_voter_and_counts_totals_only(client, monkeypatch, capsys):
    case = open_case(client, monkeypatch)
    path = "/j/" + case["id"]
    before = client.get(path).get_data(as_text=True)
    assert "/static/og-ja.png" in before and 'ping="/j/tap/before"' in before and "ct=jury" in before
    assert "AIは同じ" not in before and "見方が分かれ" not in before  # 投票前にAIの判決をにおわせない
    assert client.get("/static/og-ja.png").status_code == 200
    capsys.readouterr()
    client.post(path + "/vote", data={"choice": "yes"})
    client.post(path + "/vote", data={"choice": "no"})
    after = client.get(path).get_data(as_text=True)
    assert "同じ見方" in after and 'ping="/j/tap/voted"' in after
    other = proxy.app.test_client()
    other.post(path + "/vote", data={"choice": "no"})
    assert "見方が分かれ" in other.get(path).get_data(as_text=True)
    assert client.post("/j/tap/voted").status_code == 204
    client.post("/j/tap/evil")
    out = capsys.readouterr().out
    assert out.count("kind=jury_vote first=1") == 1 and out.count("kind=jury_vote first=0") == 1
    assert out.count("kind=store_tap") == 1 and case["id"] not in out


def test_vote_cookie_from_31_still_blocks_second_vote(client, monkeypatch):
    case = open_case(client, monkeypatch)
    path = "/j/" + case["id"]
    client.set_cookie("localhost", "voted", "1", path=path)
    client.post(path + "/vote", data={"choice": "yes"})
    assert client.get("/v1/jury/" + case["id"], headers=AUTH).get_json() == {"yes": 0, "maybe": 0, "no": 0}
    page = client.get(path).get_data(as_text=True)
    assert "陪審の評決" in page and "見方" not in page


def test_expired_case_is_hidden_and_purged(client, monkeypatch):
    case = open_case(client, monkeypatch)
    store = proxy.jury_box._store
    store.docs[case["id"]]["expires_at"] = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
    assert client.get("/j/" + case["id"]).status_code == 404
    assert client.post("/j/" + case["id"] + "/vote", data={"choice": "yes"}).status_code == 404
    open_case(client, monkeypatch)
    assert case["id"] not in store.docs


def test_only_server_signed_summaries_are_published(client):
    good = trial.sign_jury(JURY, 80, "ja", "test-key")
    raw, sig = good.split(".")
    for bad in [None, "", "a.b", raw + "." + "0" * 64, "x" + good, "あ.い", trial.sign_jury(JURY, 80, "ja", "other"),
                trial.sign_jury(JURY, 80, "ja", "test-key", now=1)]:
        assert client.post("/v1/jury", headers=AUTH, json={"jury_token": bad}).status_code == 400


def test_config_reports_store_outage(client, monkeypatch):
    assert client.get("/v1/config", headers=AUTH).get_json() == {"jury": True}
    monkeypatch.setattr(jury.MemoryStore, "get", lambda *a: 1 / 0)
    proxy._jury_status["at"] = 0
    assert client.get("/v1/config", headers=AUTH).get_json() == {"jury": False}
    assert client.get("/j/x").status_code == 503


def test_legacy_route_keeps_contract(client, monkeypatch):
    sent = {}

    def fake(url, headers, json, timeout):
        sent.update(json)
        return Resp({"couple_possibility": 1})
    monkeypatch.setattr(proxy.requests, "post", fake)
    r = client.post("/", headers=AUTH, json={"contents": [{"parts": [{"text": "a"}]}],
                                             "generationConfig": {"maxOutputTokens": 1024}})
    cfg = sent["generationConfig"]
    assert r.status_code == 200 and cfg["thinkingConfig"]["thinkingBudget"] == 0 and cfg["maxOutputTokens"] == 1024
    assert set(cfg["responseSchema"]["required"]) == {"couple_possibility", "judgment_reason",
                                                      "improvement_suggestion", "encouragement_message"}


def test_rate_limit_shared_with_legacy(client, monkeypatch):
    gemini(monkeypatch, *[Resp(verdict()) for _ in range(20)])
    codes = [post(client).status_code for _ in range(21)]
    assert codes[:20] == [200] * 20 and codes[20] == 429


def test_unreachable_firestore_fails_fast(client, monkeypatch):
    """保存先の不調が、判定や 2.0 の `/` を巻き込んで止めないこと。"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:9")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test")
    box = jury.Jury(jury.FirestoreStore())
    body = dict(JURY, score=80, lang="ja")

    def outage(call):
        with pytest.raises(jury.StoreUnavailable):
            call()
    start = time.time()
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(outage, [lambda: box.get("x"), lambda: box.create(body), lambda: box.vote("x", "yes"),
                               lambda: box.delete("x", "k")] * 3))
    assert time.time() - start < 20
    assert box.available() is False


def test_every_language_has_prompt_page_and_preview(client):
    keys = set(jury_text.TEXT["ja"])
    assert set(jury_text.TEXT) == set(trial.LANGUAGES)
    for lang, text in jury_text.TEXT.items():
        assert set(text) == keys and all(text.values()), lang
        assert os.path.exists(os.path.join(proxy.app.static_folder, f"og-{lang}.png")), lang
        assert trial.parse_request({"lang": lang, "messages": MSGS})[0] == lang
        page = client.get("/j/nothing", headers={"Accept-Language": lang}).get_data(as_text=True)
        assert text["gone"] in page, lang
